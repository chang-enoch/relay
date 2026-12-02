# Postgres (RDS) and Valkey (ElastiCache), both in the private subnets, both the
# smallest Graviton size, single-AZ, encrypted at rest and in transit.

# ---------------------------------------------------------------- Postgres

resource "random_password" "db" {
  length           = 32
  override_special = "-_=+.~" # RDS forbids / @ " and space; these are URL-safe too
}

# The app reads these as PGUSER / PGPASSWORD (container secrets). A Terraform-managed
# password rather than RDS's rotating one: rotation would strand running tasks, which
# connect once and reconnect with the password they started with.
resource "aws_secretsmanager_secret" "db" {
  name                    = "${var.name}/db"
  recovery_window_in_days = 0 # destroy / re-create cycles reuse the name immediately
}

resource "aws_secretsmanager_secret_version" "db" {
  secret_id     = aws_secretsmanager_secret.db.id
  secret_string = jsonencode({ username = "relay", password = random_password.db.result })
}

resource "aws_db_subnet_group" "main" {
  name       = var.name
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_instance" "main" {
  identifier     = var.name
  engine         = "postgres"
  engine_version = "17"
  instance_class = "db.t4g.micro"

  allocated_storage = 20
  storage_type      = "gp3"
  storage_encrypted = true

  db_name  = "relay"
  username = "relay"
  password = random_password.db.result

  db_subnet_group_name   = aws_db_subnet_group.main.name
  vpc_security_group_ids = [aws_security_group.db.id]
  publicly_accessible    = false
  multi_az               = false

  backup_retention_period = 1
  skip_final_snapshot     = true # rooms expire after 7 days anyway; destroy leaves nothing behind
  deletion_protection     = false
  apply_immediately       = true
}

# ---------------------------------------------------------------- Valkey (Redis-compatible)

resource "aws_elasticache_subnet_group" "main" {
  name       = var.name
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_elasticache_replication_group" "main" {
  replication_group_id = var.name
  description          = "Relay fan-out, presence and speaking floor"
  engine               = "valkey" # open-source Redis fork; same protocol, ~20% cheaper on ElastiCache
  engine_version       = "8.0"
  node_type            = "cache.t4g.micro"
  num_cache_clusters   = 1
  port                 = 6379

  subnet_group_name  = aws_elasticache_subnet_group.main.name
  security_group_ids = [aws_security_group.cache.id]

  at_rest_encryption_enabled = true
  transit_encryption_enabled = true # the app connects with rediss://
  automatic_failover_enabled = false
  snapshot_retention_limit   = 0 # nothing here needs to outlive a restart
  apply_immediately          = true
}
