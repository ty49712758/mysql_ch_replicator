import pytest

from mysql_ch_replicator.clickhouse_api import ClickhouseApi, ClickhouseSettings, default_clause
from mysql_ch_replicator.converter import MysqlToClickhouseConverter, parse_mysql_default
from mysql_ch_replicator.table_structure import TableField, TableStructure


# --- literal default extraction -------------------------------------------------


@pytest.mark.parametrize('parameters,ch_type,expected', [
    ("DEFAULT 5", "Int32", "5"),
    ("DEFAULT -1", "Int32", "-1"),
    ("DEFAULT 5.5", "Float64", "5.5"),
    ("DEFAULT 0.5", "Decimal(10, 2)", "0.5"),
    ("DEFAULT '0'", "Int32", "0"),
    ("DEFAULT '0.5'", "Decimal(10, 2)", "0.5"),
    ("DEFAULT '0'", "Nullable(Int32)", "0"),
    ("DEFAULT 'abc'", "String", "'abc'"),
    ("DEFAULT ''", "String", "''"),
    ("DEFAULT 'it''s'", "String", "'it\\'s'"),
    ("DEFAULT 'x'", "Enum8('x'=1, 'y'=2)", "'x'"),
    ("DEFAULT 'Active'", "Enum8('active'=1, 'inactive'=2)", "'active'"),
])
def test_supported_literal_defaults(parameters, ch_type, expected):
    assert parse_mysql_default(parameters, ch_type) == expected


@pytest.mark.parametrize('parameters,ch_type,expected', [
    ("DEFAULT CURRENT_TIMESTAMP", "DateTime", "now()"),
    ("DEFAULT CURRENT_TIMESTAMP", "DateTime64", "now64()"),
    ("DEFAULT CURRENT_TIMESTAMP", "DateTime64(3)", "now64(3)"),
    ("DEFAULT CURRENT_TIMESTAMP", "Nullable(DateTime64)", "now64()"),
    ("DEFAULT CURRENT_TIMESTAMP(3)", "DateTime64", "now64(3)"),
    ("DEFAULT CURRENT_TIMESTAMP(6)", "DateTime64(6)", "now64(6)"),
    ("DEFAULT CURRENT_TIMESTAMP(3)", "Nullable(DateTime64)", "now64(3)"),
    ("DEFAULT CURRENT_TIMESTAMP(3)", "DateTime", "now()"),
    ("DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP", "DateTime64", "now64()"),
    ("DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3)", "DateTime64", "now64(3)"),
])
def test_current_timestamp_defaults(parameters, ch_type, expected):
    assert parse_mysql_default(parameters, ch_type) == expected


@pytest.mark.parametrize('parameters,ch_type', [
    ("DEFAULT 1.5", "Int32"),
    ("DEFAULT '1.5'", "Int32"),
    ("DEFAULT NOW()", "DateTime"),
    ("DEFAULT CURRENT_DATE", "Date"),
    ("DEFAULT NULL", "Nullable(String)"),
    ("DEFAULT b'0'", "String"),
    ("DEFAULT _utf8mb4'abc'", "String"),
    ("NOT NULL", "Int32"),
    ("", "String"),
])
def test_unsupported_defaults_are_ignored(parameters, ch_type):
    assert parse_mysql_default(parameters, ch_type) == ''


def test_default_clause_rendering():
    assert default_clause('') == ''
    assert default_clause('5') == ' DEFAULT 5'


# --- CREATE TABLE ---------------------------------------------------------------


def make_converter():
    converter = MysqlToClickhouseConverter()
    return converter


def make_api():
    api = object.__new__(ClickhouseApi)
    api.database = 'db'
    api.clickhouse_settings = ClickhouseSettings()
    api.captured = []
    api.execute_command = api.captured.append
    return api


def test_create_table_carries_literal_defaults():
    converter = make_converter()
    mysql_structure = TableStructure(table_name='t')
    mysql_structure.fields = [
        TableField(name='id', field_type='bigint', parameters='NOT NULL'),
        TableField(name='age', field_type='int', parameters="NOT NULL DEFAULT 18"),
        TableField(name='name', field_type='varchar(20)', parameters="NOT NULL DEFAULT 'nobody'"),
        TableField(name='ts', field_type='timestamp', parameters="DEFAULT CURRENT_TIMESTAMP"),
    ]
    mysql_structure.primary_keys = ['id']
    mysql_structure.preprocess()

    ch_structure = converter.convert_table_structure(mysql_structure)

    api = make_api()
    api.create_table(ch_structure)

    ddl = api.captured[0]
    assert '`age` Int32 DEFAULT 18' in ddl
    assert "`name` String DEFAULT 'nobody'" in ddl
    assert '`ts` Nullable(DateTime64) DEFAULT now64()' in ddl


# --- ALTER TABLE ----------------------------------------------------------------


class FakeConfig:
    types_mapping = {}
    mysql_timezone = 'UTC'

    def is_database_matches(self, name):
        return True

    def is_table_matches(self, name):
        return True


class FakeClickhouseApi:
    def __init__(self):
        self.queries = []

    def get_on_cluster_clause(self):
        return ''

    def execute_command(self, query):
        self.queries.append(query)

    execute_ddl_command = execute_command


class FakeState:
    def __init__(self, structures):
        self.tables_structure = structures

    def save(self):
        pass


class FakeAlterDbReplicator:
    def __init__(self, mysql_structure, ch_structure):
        self.database = 'db'
        self.target_database = 'db'
        self.config = FakeConfig()
        self.state = FakeState({'t': (mysql_structure, ch_structure)})
        self.clickhouse_api = FakeClickhouseApi()

    def get_target_table_name(self, name):
        return name


def build_structure(fields):
    structure = TableStructure(table_name='t')
    structure.fields = [TableField(name=n, field_type=t, default=d) for n, t, d in fields]
    structure.primary_keys = ['id']
    structure.preprocess()
    return structure


BASE_MYSQL = [('id', 'bigint', '')]
BASE_CH = [('id', 'Int64', '')]


def run_alter(statement, mysql_fields=BASE_MYSQL, ch_fields=BASE_CH):
    mysql_structure = build_structure(mysql_fields)
    ch_structure = build_structure(ch_fields)
    replicator = FakeAlterDbReplicator(mysql_structure, ch_structure)
    MysqlToClickhouseConverter(replicator).convert_alter_query(statement, 'db')
    return replicator, ch_structure


def test_alter_add_column_carries_literal_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ADD COLUMN `country` varchar(25) DEFAULT '' NOT NULL",
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  ADD COLUMN IF NOT EXISTS `country` String DEFAULT '' AFTER id",
    ]
    assert ch_structure.get_field('country').default == "''"


def test_alter_add_column_carries_current_timestamp_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ADD COLUMN `ts` timestamp DEFAULT CURRENT_TIMESTAMP",
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  ADD COLUMN IF NOT EXISTS `ts` Nullable(DateTime64) DEFAULT now64() AFTER id",
    ]
    assert ch_structure.get_field('ts').default == 'now64()'


def test_alter_add_column_carries_current_timestamp_precision():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ADD COLUMN `ts` timestamp(3) DEFAULT CURRENT_TIMESTAMP(3)",
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  ADD COLUMN IF NOT EXISTS `ts` Nullable(DateTime64(3)) DEFAULT now64(3) AFTER id",
    ]
    assert ch_structure.get_field('ts').default == 'now64(3)'


def test_alter_modify_column_carries_literal_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` MODIFY COLUMN `id` bigint NOT NULL DEFAULT 9",
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `id` Int64 DEFAULT 9 COMMENT ''",
    ]
    assert ch_structure.get_field('id').default == '9'


def test_alter_modify_column_carries_current_timestamp_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` MODIFY COLUMN `ts` timestamp(3) DEFAULT CURRENT_TIMESTAMP(3)",
        mysql_fields=[('id', 'bigint', ''), ('ts', 'timestamp(3)', '')],
        ch_fields=[('id', 'Int64', ''), ('ts', 'Nullable(DateTime64(3))', '')],
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `ts` Nullable(DateTime64(3)) DEFAULT now64(3) COMMENT ''",
    ]
    assert ch_structure.get_field('ts').default == 'now64(3)'


def test_alter_change_column_carries_literal_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` CHANGE COLUMN `id` `id` bigint NOT NULL DEFAULT 7",
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN id Int64 DEFAULT 7 COMMENT ''",
    ]
    assert ch_structure.get_field('id').default == '7'