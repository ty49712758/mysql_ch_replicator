from prometheus_client import Gauge, Info

# Replication lag between MySQL and ClickHouse, in bytes, per database.
lag_bytes = Gauge(
    'mysql_ch_replicator_lag_bytes',
    'Replication lag in bytes for each database (MySQL latest vs processed transaction)',
    ['database'],
)

# Binlog fetch lag between the MySQL master and the locally fetched position.
binlog_lag_bytes = Gauge(
    'mysql_ch_replicator_binlog_lag_bytes',
    'Binlog fetch lag in bytes (MySQL master position vs locally fetched position)',
)

# Whether each replicator subprocess is currently alive (1) or not (0).
process_up = Gauge(
    'mysql_ch_replicator_up',
    'Whether a replicator subprocess is alive (1) or not (0)',
    ['process'],
)

# Binlog file numbers, used to derive a coarse (file-level) lag when byte lag is unavailable.
replicator_position = Gauge(
    'mysql_ch_replicator_replicator_position',
    'Binlog file number the replicator has last seen',
)

mysql_latest_position = Gauge(
    'mysql_ch_replicator_mysql_latest_position',
    'Latest binlog file number available on MySQL',
)

# Overall health: 0=ok, 1=degraded, 2=starting.
health_status = Gauge(
    'mysql_ch_replicator_health_status',
    'Overall replicator health: 0=ok, 1=degraded, 2=starting',
)

# Source (MySQL) database connection info.
source_database = Info(
    'mysql_ch_replicator_source_database',
    'Source (MySQL) database connection info',
)

# Target (ClickHouse) database connection info.
target_database = Info(
    'mysql_ch_replicator_target_database',
    'Target (ClickHouse) database connection info',
)