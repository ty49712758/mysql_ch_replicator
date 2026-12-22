import json
import os.path
import hashlib
import time
import sys
import subprocess
import pickle
from logging import getLogger
from enum import Enum

import mysql.connector

from .config import Settings
from .mysql_api import MySQLApi
from .clickhouse_api import ClickhouseApi
from .converter import MysqlToClickhouseConverter
from .table_structure import TableStructure
from .utils import touch_all_files
from .common import Status

logger = getLogger(__name__)


def align_records_to_structure(column_names, records, table_structure: TableStructure):
    """Map MySQL rows onto the field order of the structure snapshot.

    The initial copy reads rows with ``SELECT *``, while the table structure is
    a snapshot taken when the copy started. A DDL issued while the copy is
    running (ADD/DROP COLUMN, reordering, ...) changes the shape of the returned
    rows, so aligning by column name keeps the conversion and the ClickHouse
    insert consistent:

    - columns added after the snapshot are ignored; their values arrive later
      through the binlog replay of the ``ADD COLUMN`` and the inserts that
      follow it;
    - columns dropped after the snapshot are filled with ``None`` (converted to
      the ClickHouse default); the replayed ``DROP COLUMN`` removes them anyway.

    Returns ``(aligned_records, missing_fields, extra_fields)``.
    """
    field_names = [field.name for field in table_structure.fields]
    if column_names == field_names:
        # Fast path: no structure drift, the rows already match the snapshot.
        return records, [], []

    index_by_name = {name: idx for idx, name in enumerate(column_names)}
    field_name_set = set(field_names)
    missing_fields = [name for name in field_names if name not in index_by_name]
    extra_fields = [name for name in column_names if name not in field_name_set]

    aligned_records = [
        tuple(
            row[index_by_name[name]] if name in index_by_name else None
            for name in field_names
        )
        for row in records
    ]
    return aligned_records, missing_fields, extra_fields


def split_int_range(min_value, max_value, total_workers):
    """Split [min_value, max_value] into disjoint per-worker key ranges.

    Each range is (start, end): start is inclusive and end is exclusive, except
    for the last worker whose end is None so rows inserted above the original
    maximum are still covered.
    """
    span = max_value - min_value + 1
    step = (span + total_workers - 1) // total_workers
    ranges = []
    for worker_id in range(total_workers):
        start = min_value + worker_id * step
        end = None if worker_id == total_workers - 1 else min_value + (worker_id + 1) * step
        ranges.append((start, end))
    return ranges


class DbReplicatorInitial:
    
    SAVE_STATE_INTERVAL = 10
    BINLOG_TOUCH_INTERVAL = 120

    def __init__(self, replicator):
        self.replicator = replicator
        self.last_touch_time = 0
        self.last_save_state_time = 0

    def create_initial_structure(self):
        self.replicator.state.status = Status.CREATING_INITIAL_STRUCTURES
        for table in self.replicator.state.tables:
            self.create_initial_structure_table(table)
        self.replicator.state.save()

    def parse_tables_structure(self):
        for table in self.replicator.state.tables:
            if not self.replicator.config.is_table_matches(table):
                continue
            if self.replicator.single_table and self.replicator.single_table != table:
                continue
            mysql_create_statement = self.replicator.mysql_api.get_table_create_statement(table)
            mysql_structure = self.replicator.converter.parse_mysql_table_structure(
                mysql_create_statement, required_table_name=table,
            )
            target_table_name = self.replicator.get_target_table_name(table)
            
            if self.replicator.skip_initial_replication:
                clickhouse_structure = self.replicator.clickhouse_api.get_table_structure(target_table_name)
                clickhouse_structure.preprocess()
            else:
                clickhouse_structure = self.replicator.converter.convert_table_structure(mysql_structure)
                clickhouse_structure.table_name = target_table_name
            
            self.replicator.state.tables_structure[table] = (mysql_structure, clickhouse_structure)

    def create_initial_structure_table(self, table_name):
        if not self.replicator.config.is_table_matches(table_name):
            return

        if self.replicator.single_table and self.replicator.single_table != table_name:
            return

        mysql_create_statement = self.replicator.mysql_api.get_table_create_statement(table_name)
        mysql_structure = self.replicator.converter.parse_mysql_table_structure(
            mysql_create_statement, required_table_name=table_name,
        )
        self.validate_mysql_structure(mysql_structure)
        clickhouse_structure = self.replicator.converter.convert_table_structure(mysql_structure)
        
        target_table_name = self.replicator.get_target_table_name(table_name)
        clickhouse_structure.table_name = target_table_name
        
        # Always set if_not_exists to True to prevent errors when tables already exist
        clickhouse_structure.if_not_exists = True
        
        self.replicator.state.tables_structure[table_name] = (mysql_structure, clickhouse_structure)
        indexes = self.replicator.config.get_indexes(self.replicator.database, table_name)
        partition_bys = self.replicator.config.get_partition_bys(
            self.replicator.database, table_name, clickhouse_structure,
        )
        order_bys = self.replicator.config.get_order_bys(self.replicator.database, table_name)

        if not self.replicator.is_parallel_worker:
            # Drop table if multiple MySQL databases map to same ClickHouse database
            if self.replicator.is_multi_mysql_to_single_ch:
                logger.info(f'dropping table {target_table_name} before recreating (multi-mysql-to-single-ch mode)')
                self.replicator.clickhouse_api.drop_table(target_table_name)
            
            self.replicator.clickhouse_api.create_table(clickhouse_structure, additional_indexes=indexes, additional_partition_bys=partition_bys, additional_order_bys=order_bys)

    def validate_mysql_structure(self, mysql_structure: TableStructure):
        for key_idx in mysql_structure.primary_key_ids:
            primary_field = mysql_structure.fields[key_idx]
            if 'not null' not in primary_field.parameters.lower():
                logger.warning('primary key validation failed')
                logger.warning(
                    f'\n\n\n    !!!  WARNING - PRIMARY KEY NULLABLE (field "{primary_field.name}", table "{mysql_structure.table_name}") !!!\n\n'
                    'There could be errors replicating nullable primary key\n'
                    'Please ensure all tables has NOT NULL parameter for primary key\n'
                    'Or mark tables as skipped, see "exclude_tables" option\n\n\n'
                )

    def prevent_binlog_removal(self):
        if time.time() - self.last_touch_time < self.BINLOG_TOUCH_INTERVAL:
            return
        binlog_directory = os.path.join(self.replicator.config.binlog_replicator.data_dir, self.replicator.database)
        logger.info(f'touch binlog {binlog_directory}')
        if not os.path.exists(binlog_directory):
            return
        self.last_touch_time = time.time()
        touch_all_files(binlog_directory)

    def save_state_if_required(self, force=False):
        curr_time = time.time()
        if curr_time - self.last_save_state_time < self.SAVE_STATE_INTERVAL and not force:
            return
        self.last_save_state_time = curr_time
        self.replicator.state.tables_last_record_version = self.replicator.clickhouse_api.tables_last_record_version
        self.replicator.state.save()

    def perform_initial_replication(self):
        self.replicator.clickhouse_api.database = self.replicator.target_database_tmp
        logger.info('running initial replication')
        self.replicator.state.status = Status.PERFORMING_INITIAL_REPLICATION
        self.replicator.state.save()
        start_table = self.replicator.state.initial_replication_table
        for table in self.replicator.state.tables:
            if start_table and table != start_table:
                continue
            if self.replicator.single_table and self.replicator.single_table != table:
                continue
            self.perform_initial_replication_table(table)
            start_table = None

        if not self.replicator.is_parallel_worker:
            # Verify table structures after replication but before swapping databases
            self.verify_table_structures_after_replication()
            
            # Skip database swap if:
            # 1. ignore_deletes is enabled - we're replicating directly to target
            # 2. Multiple MySQL databases map to same ClickHouse database - we're replicating directly to target
            # 3. cluster_mode is enabled - bcz once Distributed & Replicated tables are created we can't change their schema.
            should_skip_db_swap = (
                self.replicator.config.ignore_deletes or 
                self.replicator.is_multi_mysql_to_single_ch or 
                self.replicator.config.cluster_mode
            )
            
            if not should_skip_db_swap:
                logger.info(f'initial replication - swapping database')
                if self.replicator.target_database in self.replicator.clickhouse_api.get_databases():
                    self.replicator.clickhouse_api.execute_command(
                        f'RENAME DATABASE `{self.replicator.target_database}` TO `{self.replicator.target_database}_old`',
                    )
                    self.replicator.clickhouse_api.execute_command(
                        f'RENAME DATABASE `{self.replicator.target_database_tmp}` TO `{self.replicator.target_database}`',
                    )
                    self.replicator.clickhouse_api.drop_database(f'{self.replicator.target_database}_old')
                else:
                    self.replicator.clickhouse_api.execute_command(
                        f'RENAME DATABASE `{self.replicator.target_database_tmp}` TO `{self.replicator.target_database}`',
                    )
            self.replicator.clickhouse_api.database = self.replicator.target_database
            # Execute post-initial-replication commands
            self.execute_post_initial_replication_commands()
        logger.info(f'initial replication - done')

    def perform_initial_replication_table(self, table_name):
        logger.info(f'running initial replication for table {table_name}')

        if not self.replicator.config.is_table_matches(table_name):
            logger.info(f'skip table {table_name} - not matching any allowed table')
            return

        if not self.replicator.is_parallel_worker and self.replicator.config.initial_replication_threads > 1:
            self.replicator.state.initial_replication_table = table_name
            self.replicator.state.initial_replication_max_primary_key = None
            self.replicator.state.save()
            self.perform_initial_replication_table_parallel(table_name)
            return

        max_primary_key = None
        if self.replicator.state.initial_replication_table == table_name:
            # continue replication from saved position
            max_primary_key = self.replicator.state.initial_replication_max_primary_key
            logger.info(f'continue from primary key {max_primary_key}')
        else:
            # starting replication from zero
            logger.info(f'replicating from scratch')
            self.replicator.state.initial_replication_table = table_name
            self.replicator.state.initial_replication_max_primary_key = None
            self.replicator.state.save()

        mysql_table_structure, clickhouse_table_structure = self.replicator.state.tables_structure[table_name]

        logger.debug(f'mysql table structure: {mysql_table_structure}')
        logger.debug(f'clickhouse table structure: {clickhouse_table_structure}')

        field_types = [field.field_type for field in clickhouse_table_structure.fields]

        primary_keys = clickhouse_table_structure.primary_keys
        primary_key_ids = clickhouse_table_structure.primary_key_ids
        primary_key_types = [field_types[key_idx] for key_idx in primary_key_ids]

        stats_number_of_records = 0
        last_stats_dump_time = time.time()
        last_alignment_warning = None

        while True:

            query_start_values = None
            if max_primary_key is not None:
                query_start_values = max_primary_key.copy()
                for i in range(len(query_start_values)):
                    key_type = primary_key_types[i]
                    value = query_start_values[i]
                    if 'int' not in key_type.lower():
                        value = f"'{value}'"
                        query_start_values[i] = value

            try:
                column_names, records = self.replicator.mysql_api.get_records(
                    table_name=table_name,
                    order_by=primary_keys,
                    limit=self.replicator.config.initial_replication_batch_size,
                    start_value=query_start_values,
                    worker_id=self.replicator.worker_id,
                    total_workers=self.replicator.total_workers,
                    range_start=self.replicator.worker_range_start,
                    range_end=self.replicator.worker_range_end,
                )
            except mysql.connector.errors.ProgrammingError as e:
                # A table that was dropped or renamed while it was being copied
                # (errno 1146) cannot be told apart from a rename here and would
                # silently lose the rows that were not copied yet, so it stays
                # fatal - exactly as before.
                if e.errno == 1054:
                    raise Exception(
                        f'primary key of table {table_name} was changed during initial replication, '
                        f'which is not supported - remove the state file and restart initial replication'
                    ) from e
                raise

            logger.debug(f'extracted {len(records)} records from mysql')

            records, missing_fields, extra_fields = align_records_to_structure(
                column_names, records, mysql_table_structure,
            )
            if missing_fields and extra_fields:
                # A column disappeared while another one appeared: most likely a
                # RENAME COLUMN / CHANGE COLUMN. Aligning by name cannot recover
                # the values of a renamed column - the rows copied after the
                # rename would silently get the column default instead - so fail
                # instead of losing data. Pure ADD COLUMN (only extra), pure DROP
                # COLUMN (only missing) and column reordering (neither) are still
                # tolerated below.
                raise Exception(
                    f'table {table_name} lost columns {missing_fields} and gained columns {extra_fields} '
                    f'during initial replication - this looks like a RENAME COLUMN / CHANGE COLUMN, '
                    f'which is not supported during the initial copy. '
                    f'Remove the state file and restart the initial replication after the change.'
                )
            if (missing_fields or extra_fields) and (missing_fields, extra_fields) != last_alignment_warning:
                last_alignment_warning = (missing_fields, extra_fields)
                logger.warning(
                    f'table {table_name} structure changed during initial replication '
                    f'(dropped columns: {missing_fields}, added columns: {extra_fields}) - '
                    f'aligning rows by column name; added column values are filled by binlog replay'
                )

            records = self.replicator.converter.convert_records(records, mysql_table_structure, clickhouse_table_structure)

            if self.replicator.config.debug_log_level:
                logger.debug(f'records: {records}')

            if not records:
                break
            target_table_name = self.replicator.get_target_table_name(table_name)
            self.replicator.clickhouse_api.insert(target_table_name, records, table_structure=clickhouse_table_structure)
            for record in records:
                record_primary_key = [record[key_idx] for key_idx in primary_key_ids]
                if max_primary_key is None:
                    max_primary_key = record_primary_key
                else:
                    max_primary_key = max(max_primary_key, record_primary_key)

            self.replicator.state.initial_replication_max_primary_key = max_primary_key
            self.save_state_if_required()
            self.prevent_binlog_removal()

            stats_number_of_records += len(records)
            
            # Test flag: Exit early if we've replicated enough records for testing
            if (self.replicator.initial_replication_test_fail_records is not None and 
                stats_number_of_records >= self.replicator.initial_replication_test_fail_records):
                logger.info(
                    f'TEST MODE: Exiting initial replication after {stats_number_of_records} records '
                    f'(limit: {self.replicator.initial_replication_test_fail_records})'
                )
                return
            
            curr_time = time.time()
            if curr_time - last_stats_dump_time >= 60.0:
                last_stats_dump_time = curr_time
                logger.info(
                    f'replicating {table_name}, '
                    f'replicated {stats_number_of_records} records, '
                    f'primary key: {max_primary_key}',
                )

        logger.info(
            f'finish replicating {table_name}, '
            f'replicated {stats_number_of_records} records, '
            f'primary key: {max_primary_key}',
        )
        self.save_state_if_required(force=True)

    def verify_table_structures_after_replication(self):
        """
        Check the MySQL table structures after the initial copy.

        DDL is allowed while the initial copy is running: the binlog position was
        recorded before the copy started, so every DDL issued during the copy is
        in the replay window and is applied to ClickHouse right after the copy.
        Column level changes (ADD/DROP/MODIFY/CHANGE) are therefore logged and
        left to the replay instead of aborting the replication.

        A primary key or charset change cannot be recovered this way (the copy was
        paginated by the old primary key and the ClickHouse table was created with
        it), so those are still reported as fatal.
        """
        logger.info('Verifying table structures after initial replication')

        changed_tables = []
        fatal_tables = []

        for table_name in self.replicator.state.tables:
            if not self.replicator.config.is_table_matches(table_name):
                continue
                
            if self.replicator.single_table and self.replicator.single_table != table_name:
                continue

            # A table dropped or renamed during the copy is fatal: it cannot be
            # told apart from a rename, and skipping it would lose the rows the
            # copy did not reach yet.
            current_mysql_create_statement = self.replicator.mysql_api.get_table_create_statement(table_name)
            current_mysql_structure = self.replicator.converter.parse_mysql_table_structure(
                current_mysql_create_statement, required_table_name=table_name,
            )
            
            # Get the original structure used at the start of replication
            original_mysql_structure, _ = self.replicator.state.tables_structure.get(table_name, (None, None))
            
            if not original_mysql_structure:
                logger.warning(f'Could not find original structure for table {table_name}')
                continue

            if original_mysql_structure.charset != current_mysql_structure.charset:
                fatal_tables.append(f'{table_name} (charset changed)')
                continue

            if original_mysql_structure.primary_keys != current_mysql_structure.primary_keys:
                fatal_tables.append(f'{table_name} (primary key changed)')
                continue

            # Compare the structures in a deterministic way
            if self._compare_table_structures(original_mysql_structure, current_mysql_structure):
                logger.info(f'Table structure verification passed for {table_name}')
            else:
                logger.warning(
                    f'table {table_name} structure changed during initial replication - '
                    f'the change will be applied by binlog replay'
                )
                changed_tables.append(table_name)

        if fatal_tables:
            error_message = (
                f"Unsupported table structure changes detected in: {', '.join(fatal_tables)}. "
                "Primary key and charset changes cannot be applied during initial replication. "
                "Remove the state file and restart the initial replication to pick up the new structure."
            )
            logger.error(error_message)
            raise Exception(error_message)

        if changed_tables:
            logger.warning(
                f'table structure changes during initial replication: {", ".join(changed_tables)}. '
                f'They are applied to ClickHouse by the binlog replay. If a column was dropped or '
                f'renamed, rows copied after the change may miss its values - remove the state file '
                f'and restart the initial replication if that matters.'
            )

        logger.info('Table structure verification completed')
    
    def _compare_table_structures(self, struct1, struct2):
        """
        Compare two TableStructure objects in a deterministic way.
        Returns True if the structures are equivalent, False otherwise.
        """
        # Compare basic attributes
        if struct1.table_name != struct2.table_name:
            logger.info(f"Table name mismatch: {struct1.table_name} vs {struct2.table_name}")
            return False
            
        if struct1.charset != struct2.charset:
            logger.info(f"Charset mismatch: {struct1.charset} vs {struct2.charset}")
            return False
            
        # Compare primary keys (order matters)
        if len(struct1.primary_keys) != len(struct2.primary_keys):
            logger.info(f"Primary key count mismatch: {len(struct1.primary_keys)} vs {len(struct2.primary_keys)}")
            return False
            
        for i, key in enumerate(struct1.primary_keys):
            if key != struct2.primary_keys[i]:
                logger.info(f"Primary key mismatch at position {i}: {key} vs {struct2.primary_keys[i]}")
                return False
                
        # Compare fields (count and attributes)
        if len(struct1.fields) != len(struct2.fields):
            logger.info(f"Field count mismatch: {len(struct1.fields)} vs {len(struct2.fields)}")
            return False
            
        for i, field1 in enumerate(struct1.fields):
            field2 = struct2.fields[i]
            
            if field1.name != field2.name:
                logger.info(f"Field name mismatch at position {i}: {field1.name} vs {field2.name}")
                return False
                
            if field1.field_type != field2.field_type:
                logger.info(f"Field type mismatch for {field1.name}: {field1.field_type} vs {field2.field_type}")
                return False
                
            # Compare parameters - normalize whitespace to avoid false positives
            params1 = ' '.join(field1.parameters.lower().split())
            params2 = ' '.join(field2.parameters.lower().split())
            if params1 != params2:
                logger.info(f"Field parameters mismatch for {field1.name}: {params1} vs {params2}")
                return False
                
        return True

    def get_worker_table_ranges(self, table_name):
        """Return per-worker (start, end) ranges for a table, or None to fall back to hash sharding.

        The ranges are persisted in the main state file so a resumed initial
        replication keeps the same boundaries; otherwise rows around shifted
        boundaries could be skipped or copied twice.
        """
        total_workers = self.replicator.config.initial_replication_threads
        saved = self.replicator.state.initial_replication_ranges.get(table_name)
        if saved and saved.get('total_workers') == total_workers:
            return [tuple(bounds) for bounds in saved['ranges']]

        ranges = self.compute_worker_table_ranges(table_name, total_workers)
        if ranges is None:
            self.replicator.state.initial_replication_ranges.pop(table_name, None)
            return None

        self.replicator.state.initial_replication_ranges[table_name] = {
            'total_workers': total_workers,
            'ranges': [list(bounds) for bounds in ranges],
        }
        return ranges

    def compute_worker_table_ranges(self, table_name, total_workers):
        structure = self.replicator.state.tables_structure.get(table_name)
        if not structure:
            return None
        _, clickhouse_table_structure = structure
        primary_keys = clickhouse_table_structure.primary_keys
        if not primary_keys:
            return None

        leading_key = primary_keys[0]
        min_value, max_value = self.replicator.mysql_api.get_column_min_max(table_name, leading_key)
        if isinstance(min_value, bool) or isinstance(max_value, bool):
            return None
        if not isinstance(min_value, int) or not isinstance(max_value, int) or max_value < min_value:
            return None

        ranges = split_int_range(min_value, max_value, total_workers)
        logger.info(
            f'using range partitioning for table {table_name} on {leading_key}: '
            f'min={min_value}, max={max_value}, ranges={ranges}'
        )
        return ranges

    def remove_worker_state_files(self, table_name):
        """Drop stale worker checkpoints left by the old hash-based sharding.

        Worker checkpoints store max keys produced by the previous hash filter;
        resuming them under range partitioning could skip rows, so when ranges
        are computed for the first time the table is copied again from scratch.
        """
        total_workers = self.replicator.config.initial_replication_threads
        table_identifier = hashlib.sha256(table_name.encode('utf-8')).hexdigest()[:16]
        data_dir = os.path.join(
            self.replicator.config.binlog_replicator.data_dir,
            self.replicator.database,
        )
        removed = []
        for worker_id in range(total_workers):
            path = os.path.join(
                data_dir,
                f'state_worker_{worker_id}_of_{total_workers}_{table_identifier}.pckl',
            )
            if os.path.exists(path):
                os.remove(path)
                removed.append(path)
        if removed:
            logger.warning(
                f'removed {len(removed)} stale worker state file(s) for table {table_name} '
                f'because range partitioning was just enabled - the table will be copied from scratch'
            )

    def perform_initial_replication_table_parallel(self, table_name):
        """
        Execute initial replication for a table using multiple parallel worker processes.
        Each worker will handle a portion of the table based on its worker_id and total_workers.
        """
        logger.info(f"Starting parallel replication for table {table_name} with {self.replicator.config.initial_replication_threads} workers")

        saved_ranges = self.replicator.state.initial_replication_ranges.get(table_name)
        ranges_were_saved = (
            saved_ranges is not None
            and saved_ranges.get('total_workers') == self.replicator.config.initial_replication_threads
        )
        worker_ranges = self.get_worker_table_ranges(table_name)
        if worker_ranges is not None and not ranges_were_saved:
            self.remove_worker_state_files(table_name)
            self.replicator.state.save()

        # Create and launch worker processes
        processes = []
        for worker_id in range(self.replicator.config.initial_replication_threads):
            # Prepare command to launch a worker process
            cmd = [
                sys.executable, "-m", "mysql_ch_replicator.main",
                "db_replicator",  # Required positional mode argument
                "--config", self.replicator.settings_file,
                "--db", self.replicator.database,
                "--worker_id", str(worker_id),
                "--total_workers", str(self.replicator.config.initial_replication_threads),
                "--table", table_name,
                "--target_db", self.replicator.target_database_tmp,
                "--initial_only=True",
            ]
            if worker_ranges is not None:
                range_start, range_end = worker_ranges[worker_id]
                cmd.extend(["--range_start", str(range_start)])
                if range_end is not None:
                    cmd.extend(["--range_end", str(range_end)])
                
            logger.info(f"Launching worker {worker_id}: {' '.join(cmd)}")
            process = subprocess.Popen(cmd)
            processes.append(process)
        
        # Wait for all worker processes to complete
        logger.info(f"Waiting for {len(processes)} workers to complete replication of {table_name}")
        
        try:
            while processes:
                for i, process in enumerate(processes[:]):
                    # Check if process is still running
                    if process.poll() is not None:
                        exit_code = process.returncode
                        if exit_code == 0:
                            logger.info(f"Worker process {i} completed successfully")
                        else:
                            logger.error(f"Worker process {i} failed with exit code {exit_code}")
                            # Optional: can raise an exception here to abort the entire operation
                            raise Exception(f"Worker process failed with exit code {exit_code}")
                        
                        processes.remove(process)
                
                if processes:
                    # Wait a bit before checking again
                    time.sleep(0.1)
                    
                    # Every 30 seconds, log progress
                    if int(time.time()) % 30 == 0:
                        logger.info(f"Still waiting for {len(processes)} workers to complete")
        except KeyboardInterrupt:
            logger.warning("Received interrupt, terminating worker processes")
            for process in processes:
                process.terminate()
            raise
        
        logger.info(f"All workers completed replication of table {table_name}")
        
        # Consolidate record versions from all worker states
        logger.info(f"Consolidating record versions from worker states for table {table_name}")
        self.consolidate_worker_record_versions(table_name)
        if self.replicator.state.initial_replication_ranges.pop(table_name, None) is not None:
            self.replicator.state.save()
        
    def consolidate_worker_record_versions(self, table_name):
        """
        Query ClickHouse directly to get the maximum record version for the specified table
        and update the main state with this version.
        """
        logger.info(f"Getting maximum record version from ClickHouse for table {table_name}")
        
        target_table_name = self.replicator.get_target_table_name(table_name)
        # Query ClickHouse for the maximum record version
        max_version = self.replicator.clickhouse_api.get_max_record_version(target_table_name)
        
        if max_version is not None and max_version > 0:
            current_version = self.replicator.state.tables_last_record_version.get(table_name, 0)
            if max_version > current_version:
                logger.info(f"Updating record version for table {table_name} from {current_version} to {max_version}")
                self.replicator.state.tables_last_record_version[table_name] = max_version
                self.replicator.state.save()
            else:
                logger.info(f"Current version {current_version} is already up-to-date with ClickHouse version {max_version}")
        else:
            logger.warning(f"No record version found in ClickHouse for table {table_name}")

    def execute_post_initial_replication_commands(self):
        """
        Execute custom commands after initial replication finishes.
        Commands are configured per database in the config file.
        """
        commands = self.replicator.config.get_post_initial_replication_commands(self.replicator.database)
        
        if not commands:
            logger.info(f'No post-initial-replication commands configured for database {self.replicator.database}')
            return
        
        logger.info(f'Executing {len(commands)} post-initial-replication commands for database {self.replicator.database}')
       
        # we should not execute USE <db> through clickhouse_api.execute_command instead we should have ch_api.set_database function
        # todo: https://github.com/bakwc/mysql_ch_replicator/issues/225
        self.replicator.clickhouse_api.execute_command(f'USE `{self.replicator.target_database}`')
        
        for i, command in enumerate(commands, 1):
            logger.info(f'Executing command {i}/{len(commands)}: {command[:100]}...')
            self.replicator.clickhouse_api.execute_command(command)
            logger.info(f'Command {i}/{len(commands)} executed successfully')
        
        logger.info(f'All post-initial-replication commands executed successfully')
