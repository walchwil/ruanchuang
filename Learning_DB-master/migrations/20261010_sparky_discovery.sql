-- Additive MySQL 8 migration. Parent user_information must already exist.
-- Learning_DB startup also creates these tables and indexes through SQLAlchemy.

CREATE TABLE IF NOT EXISTS sparky_discovery_cache (
	id VARCHAR(64) NOT NULL,
	user_id INTEGER NOT NULL,
	external_date DATE NOT NULL,
	screenshot_fingerprint VARCHAR(64) NOT NULL,
	pipeline_revision VARCHAR(64) NOT NULL,
	association JSON NOT NULL,
	assessment JSON NOT NULL,
	anchors JSON NOT NULL,
	sources JSON NOT NULL,
	created_at DATETIME NOT NULL,
	expires_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(user_id) REFERENCES user_information (id),
	KEY `ix_sparky_cache_lookup` (`user_id`, `external_date`, `screenshot_fingerprint`, `pipeline_revision`)
);

CREATE TABLE IF NOT EXISTS sparky_discovery_jobs (
	id VARCHAR(64) NOT NULL,
	user_id INTEGER NOT NULL,
	external_date DATE NOT NULL,
	scheduled_date DATE NOT NULL,
	pipeline_revision VARCHAR(64) NOT NULL,
	status VARCHAR(16) NOT NULL,
	attempts INTEGER NOT NULL,
	lease_token VARCHAR(64),
	lease_until DATETIME,
	next_attempt_at DATETIME NOT NULL,
	input_signature VARCHAR(64),
	result JSON,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(user_id) REFERENCES user_information (id),
	KEY `ix_sparky_jobs_due` (`status`, `next_attempt_at`, `lease_until`),
	KEY `ix_sparky_jobs_owner_day` (`user_id`, `external_date`, `scheduled_date`)
);
