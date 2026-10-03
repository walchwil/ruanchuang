-- MySQL Workbench Forward Engineering

SET @OLD_UNIQUE_CHECKS=@@UNIQUE_CHECKS, UNIQUE_CHECKS=0;
SET @OLD_FOREIGN_KEY_CHECKS=@@FOREIGN_KEY_CHECKS, FOREIGN_KEY_CHECKS=0;
SET @OLD_SQL_MODE=@@SQL_MODE, SQL_MODE='ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION';

-- -----------------------------------------------------
-- Schema Learning_DB
-- -----------------------------------------------------

-- -----------------------------------------------------
-- Schema Learning_DB
-- -----------------------------------------------------
CREATE SCHEMA IF NOT EXISTS `Learning_DB` ;
USE `Learning_DB` ;

-- -----------------------------------------------------
-- Table `Learning_DB`.`user_information`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`user_information` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `name` VARCHAR(45) NULL,
  `email` VARCHAR(45) NULL UNIQUE,
  `password` VARCHAR(255) NULL,
  `gender` ENUM('male', 'female') NULL,
  `age` INT NULL,
  `current_subject` VARCHAR(100) NULL,
  PRIMARY KEY (`id`),
  INDEX `idx_email` (`email` ASC) VISIBLE)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`source_documents`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`source_documents` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `user_id` INT NULL,
  `file_name` LONGTEXT NULL,
  `file_path` LONGTEXT NULL,
  `upload_date` DATE NOT NULL,
  `processed_status` ENUM('Pending', 'Done', 'Failed') NOT NULL,
  PRIMARY KEY (`id`),
  INDEX `users.id_idx` (`user_id` ASC) VISIBLE,
  CONSTRAINT `fk_sourcedocuments_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`source_document_requests`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`source_document_requests` (
  `user_id` INT NOT NULL,
  `client_request_id` VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  `source_document_id` INT NULL,
  `input_sha256` VARCHAR(64) NOT NULL,
  PRIMARY KEY (`user_id`, `client_request_id`),
  FOREIGN KEY (`user_id`) REFERENCES `Learning_DB`.`user_information` (`id`),
  FOREIGN KEY (`source_document_id`) REFERENCES `Learning_DB`.`source_documents` (`id`))
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`daily_briefs`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`daily_briefs` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `user_id` INT NULL,
  `posterior_insight` VARCHAR(100) NULL,
  `key_concepts` TEXT NULL,
  `created_at` DATETIME NULL,
  `next_review_date` DATE NULL,
  `review_stage` INT NULL,
  `User_reflect` TEXT NULL,
  `source_handouts` VARCHAR(100) NULL,
  `origin` ENUM('SC','PDF') NULL,
  `prompt_question` TEXT NULL,
  PRIMARY KEY (`id`),
  INDEX `users.id_idx` (`user_id` ASC) VISIBLE,
  INDEX `idx_dailybriefs_created_at` (`created_at` ASC) VISIBLE,
  CONSTRAINT `fk_dailybriefs_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`daily_brief_requests`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`daily_brief_requests` (
  `user_id` INT NOT NULL,
  `client_request_id` VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  `daily_brief_id` INT NULL,
  `input_sha256` VARCHAR(64) NOT NULL,
  PRIMARY KEY (`user_id`, `client_request_id`),
  FOREIGN KEY (`user_id`) REFERENCES `Learning_DB`.`user_information` (`id`),
  FOREIGN KEY (`daily_brief_id`) REFERENCES `Learning_DB`.`daily_briefs` (`id`))
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`review_logs`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`review_logs` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `user_id` INT NULL,
  `brief_id` INT NULL,
  `review_at` DATETIME NULL,
  `feynman_score` INT NULL,
  PRIMARY KEY (`id`),
  INDEX `idx_reviewlogs_user_id` (`user_id` ASC) VISIBLE,
  INDEX `idx_reviewlogs_brief_id` (`brief_id` ASC) VISIBLE,
  CONSTRAINT `fk_reviewlogs_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION,
  CONSTRAINT `fk_reviewlogs_dailybriefs`
    FOREIGN KEY (`brief_id`)
    REFERENCES `Learning_DB`.`daily_briefs` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`knowledge_tree_sessions`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`knowledge_tree_sessions` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `session_id` VARCHAR(128) NOT NULL,
  `user_id` INT NULL,
  `tree_id` VARCHAR(128) NULL,
  `source` VARCHAR(255) NULL,
  `current_node_id` VARCHAR(255) NULL,
  `current_node_path` TEXT NULL,
  `current_node_title` VARCHAR(255) NULL,
  `question_count` INT NOT NULL DEFAULT 0,
  `started_at` DATETIME NOT NULL,
  `last_active_at` DATETIME NOT NULL,
  `cleared_at` DATETIME(6) NULL,
  PRIMARY KEY (`id`),
  UNIQUE INDEX `uq_knowledge_tree_sessions_session_id` (`session_id` ASC),
  INDEX `idx_knowledge_tree_sessions_user_id` (`user_id` ASC),
  INDEX `idx_knowledge_tree_sessions_tree_id` (`tree_id` ASC),
  INDEX `idx_knowledge_tree_sessions_node_id` (`current_node_id` ASC),
  CONSTRAINT `fk_knowledge_tree_sessions_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE SET NULL
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`knowledge_tree_questions`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`knowledge_tree_questions` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `session_id` INT NOT NULL,
  `user_id` INT NULL,
  `turn_index` INT NOT NULL,
  `query` TEXT NOT NULL,
  `rewritten_query` TEXT NULL,
  `tree_id` VARCHAR(128) NULL,
  `node_id` VARCHAR(255) NULL,
  `node_path` TEXT NULL,
  `node_title` VARCHAR(255) NULL,
  `retrieved_node_ids` JSON NULL,
  `retrieval_latency_ms` INT NULL,
  `answer` TEXT NULL,
  `source` VARCHAR(255) NULL,
  `created_at` DATETIME(6) NOT NULL,
  PRIMARY KEY (`id`),
  INDEX `idx_knowledge_tree_questions_session_id` (`session_id` ASC),
  INDEX `idx_knowledge_tree_questions_user_id` (`user_id` ASC),
  INDEX `idx_knowledge_tree_questions_tree_id` (`tree_id` ASC),
  INDEX `idx_knowledge_tree_questions_node_id` (`node_id` ASC),
  CONSTRAINT `fk_knowledge_tree_questions_session`
    FOREIGN KEY (`session_id`)
    REFERENCES `Learning_DB`.`knowledge_tree_sessions` (`id`)
    ON DELETE CASCADE
    ON UPDATE NO ACTION,
  CONSTRAINT `fk_knowledge_tree_questions_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE SET NULL
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- Stable owned question receipts survive history clearing.
CREATE TABLE IF NOT EXISTS `Learning_DB`.`knowledge_tree_question_requests` (
  `user_id` INT NOT NULL,
  `client_request_id` VARCHAR(64) NOT NULL,
  `input_sha256` VARCHAR(64) NOT NULL,
  `session_key` VARCHAR(128) NOT NULL,
  `question_id` INT NULL,
  PRIMARY KEY (`user_id`, `client_request_id`),
  INDEX `idx_question_receipts_session_user` (`session_key`, `user_id`)
) ENGINE = InnoDB;

-- -----------------------------------------------------
-- Table `Learning_DB`.`elite_idea_cards`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`elite_idea_cards` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `daily_brief_id` INT NULL,
  `origin_concept` VARCHAR(100) NULL,
  `meta_idea_name` VARCHAR(100) NULL,
  `meta_explanation` VARCHAR(100) NULL,
  `create_at` DATETIME NULL,
  PRIMARY KEY (`id`),
  INDEX `id_idx` (`daily_brief_id` ASC) VISIBLE,
  CONSTRAINT `fk_eliteideacards_dailybriefs`
    FOREIGN KEY (`daily_brief_id`)
    REFERENCES `Learning_DB`.`daily_briefs` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`elite_idea_cases`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`elite_idea_cases` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `meta_id` INT NULL,
  `case_title` VARCHAR(100) NULL,
  `case_content` VARCHAR(100) NULL,
  `image_path` VARCHAR(100) NULL,
  `query_rewrite` TEXT NULL,
  PRIMARY KEY (`id`),
  INDEX `id_idx` (`meta_id` ASC) VISIBLE,
  CONSTRAINT `fk_eliteideacases_eliteideacards`
    FOREIGN KEY (`meta_id`)
    REFERENCES `Learning_DB`.`elite_idea_cards` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`external_resources`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`external_resources` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `card_id` INT NULL,
  `title` VARCHAR(100) NULL,
  `url` VARCHAR(100) NULL,
  `LLM_context` TEXT NULL,
  `source` VARCHAR(100) NULL,
  PRIMARY KEY (`id`),
  INDEX `id_idx` (`card_id` ASC) VISIBLE,
  CONSTRAINT `fk_externalresources_eliteideacards`
    FOREIGN KEY (`card_id`)
    REFERENCES `Learning_DB`.`elite_idea_cards` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`user_screenshots`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`user_screenshots` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `user_id` INT NULL,
  `image_path` VARCHAR(100) NULL,
  `vlm_analysis` TEXT NULL,
  `upload_date` DATE NULL,
  PRIMARY KEY (`id`),
  INDEX `users.id_idx` (`user_id` ASC) VISIBLE,
  INDEX `idx_userscreenshots_upload_date` (`upload_date` ASC) VISIBLE,
  CONSTRAINT `fk_userscreenshots_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`association_briefs`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`association_briefs` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `user_id` INT NULL,
  `content` TEXT NULL,
  `notes_date` DATETIME NULL,
  `screenshot_date` DATE NULL,
  `created_at` DATETIME NULL,
  PRIMARY KEY (`id`),
  INDEX `users.id_idx` (`user_id` ASC) VISIBLE,
  INDEX `idx_associationbriefs_notes_date` (`notes_date` ASC) VISIBLE,
  INDEX `idx_associationbriefs_screenshot_date` (`screenshot_date` ASC) VISIBLE,
  CONSTRAINT `fk_associationbriefs_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION,
  CONSTRAINT `fk_associationbriefs_dailybriefs`
    FOREIGN KEY (`notes_date`)
    REFERENCES `Learning_DB`.`daily_briefs` (`created_at`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION,
  CONSTRAINT `fk_associationbriefs_userscreenshots`
    FOREIGN KEY (`screenshot_date`)
    REFERENCES `Learning_DB`.`user_screenshots` (`upload_date`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`knowledge_maps`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`knowledge_maps` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `user_id` INT NULL,
  `source_doc_id` INT NULL,
  `map_json` JSON NULL,
  `created_at` DATETIME NULL,
  `title` TEXT NULL,
  `summary` TEXT NULL,
  `node_count` INT NOT NULL DEFAULT 0,
  `summary_ready` BOOLEAN NOT NULL DEFAULT 0,
  `server_revision` VARCHAR(64) NULL,
  PRIMARY KEY (`id`),
  INDEX `idx_maps_user_created_id` (`user_id`, `created_at`, `id`),
  INDEX `source_documents.id_idx` (`source_doc_id` ASC) VISIBLE,
  INDEX `users.id_idx` (`user_id` ASC) VISIBLE,
  CONSTRAINT `fk_knowledgemaps_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION,
  CONSTRAINT `fk_knowledgemaps_sourcedocuments`
    FOREIGN KEY (`source_doc_id`)
    REFERENCES `Learning_DB`.`source_documents` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`map_interaction_logs`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`map_interaction_logs` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `user_id` INT NULL,
  `source_doc_id` INT NULL,
  `node_id` VARCHAR(100) NULL,
  `user_query` TEXT NULL,
  `ai_response` TEXT NULL,
  `created_at` DATETIME NULL,
  `is_distilled` INT NULL,
  PRIMARY KEY (`id`),
  INDEX `source_documents.id_idx` (`source_doc_id` ASC) VISIBLE,
  INDEX `users.id_idx` (`user_id` ASC) VISIBLE,
  CONSTRAINT `fk_mapinteractionlogs_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION,
  CONSTRAINT `fk_mapinteraction_sourcedocuments`
    FOREIGN KEY (`source_doc_id`)
    REFERENCES `Learning_DB`.`source_documents` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`map_cognitive_snapshots`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`map_cognitive_snapshots` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `user_id` INT NULL,
  `source_doc_id` INT NULL,
  `last_processed_log_id` INT NULL,
  `snapshot_content` TEXT NULL,
  `path_nodes` JSON NULL,
  `version` INT NULL,
  `last_log_id` INT NULL,
  PRIMARY KEY (`id`),
  INDEX `source_documents.id_idx` (`source_doc_id` ASC) VISIBLE,
  INDEX `users.id_idx` (`user_id` ASC) VISIBLE,
  CONSTRAINT `fk_mapcognitivesnapshots_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION,
  CONSTRAINT `fk_mapcognitivesnapshots_sourcedocuments`
    FOREIGN KEY (`source_doc_id`)
    REFERENCES `Learning_DB`.`source_documents` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`scholar_notes`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`scholar_notes` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `user_id` INT NULL,
  `daily_brief_id` INT NULL,
  `note_title` VARCHAR(100) NULL,
  `note_content` TEXT NULL,
  `created_at` DATETIME NULL,
  `updated_at` DATETIME NULL,
  PRIMARY KEY (`id`),
  INDEX `users.id_idx` (`user_id` ASC) VISIBLE,
  INDEX `daily_briefs.id_idx` (`daily_brief_id` ASC) VISIBLE,
  CONSTRAINT `fk_scholarnotes_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION,
  CONSTRAINT `fk_scholarnotes_dailybriefs`
    FOREIGN KEY (`daily_brief_id`)
    REFERENCES `Learning_DB`.`daily_briefs` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`app_usage_logs`
-- -----------------------------------------------------

-- -----------------------------------------------------
-- Table `Learning_DB`.`meeting_memos`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`meeting_memos` (
  `id` VARCHAR(64) NOT NULL,
  `user_id` INT NOT NULL,
  `raw_text` TEXT NULL,
  `summary` TEXT NULL,
  `points_json` TEXT NULL,
  `todos_json` TEXT NULL,
  `minutes_markdown` TEXT NULL,
  `audio_file_name` VARCHAR(255) NULL,
  `audio_file_size` INT NULL,
  `course_name` VARCHAR(255) NULL,
  `topic` VARCHAR(255) NULL,
  `duration` INT NULL,
  `created_at` DATETIME NOT NULL,
  `updated_at` DATETIME NOT NULL,
  PRIMARY KEY (`id`),
  INDEX `meeting_memos_user_id_idx` (`user_id` ASC),
  INDEX `meeting_memos_created_at_idx` (`created_at` ASC),
  INDEX `idx_meeting_memos_user_created_id` (`user_id`, `created_at`, `id`),
  CONSTRAINT `fk_meeting_memos_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE CASCADE
    ON UPDATE NO ACTION)
ENGINE = InnoDB;


-- -----------------------------------------------------
-- Table `Learning_DB`.`app_usage_logs`
-- -----------------------------------------------------
CREATE TABLE IF NOT EXISTS `Learning_DB`.`app_usage_logs` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `user_id` INT NULL,
  `start_time` DATETIME NULL,
  `end_time` DATETIME NULL,
  `duration_seconds` INT NULL,
  PRIMARY KEY (`id`),
  INDEX `users.id_idx` (`user_id` ASC) VISIBLE,
  CONSTRAINT `fk_appusagelogs_userinformation`
    FOREIGN KEY (`user_id`)
    REFERENCES `Learning_DB`.`user_information` (`id`)
    ON DELETE NO ACTION
    ON UPDATE NO ACTION)
ENGINE = InnoDB;

CREATE TABLE IF NOT EXISTS `Learning_DB`.`knowledge_card_snapshots` (
  `id` VARCHAR(64) NOT NULL,
  `user_id` INT NOT NULL,
  `raw_json` JSON NOT NULL,
  `created_at` DATETIME NOT NULL,
  `pdf_display_name` TEXT NULL,
  `pdf_uri` TEXT NULL,
  `category` TEXT NULL,
  `color_hex` TEXT NULL,
  `header_title` TEXT NULL,
  `header_subtitle` TEXT NULL,
  `footer_quote` TEXT NULL,
  `server_revision` VARCHAR(64) NULL,
  PRIMARY KEY (`id`),
  INDEX `knowledge_card_snapshots_user_id_idx` (`user_id`),
  INDEX `knowledge_card_snapshots_created_at_idx` (`created_at`),
  INDEX `idx_card_snapshots_user_created_id` (`user_id`, `created_at`, `id`),
  CONSTRAINT `fk_card_snapshot_user`
    FOREIGN KEY (`user_id`) REFERENCES `Learning_DB`.`user_information` (`id`)
) ENGINE = InnoDB;

CREATE TABLE IF NOT EXISTS `Learning_DB`.`knowledge_map_requests` (
  `user_id` INT NOT NULL,
  `client_request_id` VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  `knowledge_map_id` INT NULL,
  PRIMARY KEY (`user_id`, `client_request_id`),
  INDEX `knowledge_map_requests_map_idx` (`knowledge_map_id`),
  CONSTRAINT `fk_map_request_user`
    FOREIGN KEY (`user_id`) REFERENCES `Learning_DB`.`user_information` (`id`),
  CONSTRAINT `fk_map_request_map`
    FOREIGN KEY (`knowledge_map_id`) REFERENCES `Learning_DB`.`knowledge_maps` (`id`)
) ENGINE = InnoDB;

CREATE TABLE IF NOT EXISTS `Learning_DB`.`knowledge_map_index_states` (
  `map_id` INT NOT NULL,
  `user_id` INT NOT NULL,
  `desired_revision` VARCHAR(64) NOT NULL,
  `deleted` TINYINT(1) NOT NULL DEFAULT 0,
  `acknowledged_revision` VARCHAR(64) NULL,
  PRIMARY KEY (`map_id`, `user_id`),
  FOREIGN KEY (`user_id`) REFERENCES `Learning_DB`.`user_information` (`id`)
) ENGINE = InnoDB;

CREATE TABLE IF NOT EXISTS `Learning_DB`.`elite_idea_image_assets` (
  `id` VARCHAR(64) NOT NULL,
  `mime_type` VARCHAR(32) NOT NULL,
  `body` LONGBLOB NOT NULL,
  PRIMARY KEY (`id`)
) ENGINE = InnoDB;

CREATE TABLE IF NOT EXISTS `Learning_DB`.`elite_idea_snapshots` (
  `id` VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  `user_id` INT NOT NULL,
  `created_at` DATETIME NOT NULL,
  `updated_at` DATETIME NOT NULL,
  `category` TEXT NOT NULL,
  `title` TEXT NOT NULL,
  `description` TEXT NOT NULL,
  `instances` JSON NOT NULL,
  PRIMARY KEY (`id`),
  INDEX `elite_idea_snapshots_user_idx` (`user_id`),
  INDEX `elite_idea_snapshots_created_idx` (`created_at`),
  INDEX `idx_elite_snapshots_user_created_id` (`user_id`, `created_at`, `id`),
  CONSTRAINT `fk_elite_snapshot_user`
    FOREIGN KEY (`user_id`) REFERENCES `Learning_DB`.`user_information` (`id`)
) ENGINE = InnoDB;

SET SQL_MODE=@OLD_SQL_MODE;
SET FOREIGN_KEY_CHECKS=@OLD_FOREIGN_KEY_CHECKS;
SET UNIQUE_CHECKS=@OLD_UNIQUE_CHECKS;

-- Durable, account-owned SparkyLink generation history.
CREATE TABLE IF NOT EXISTS `Learning_DB`.`photo_snapshots` (
  `id` VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  `user_id` INT NOT NULL,
  `created_at` DATETIME(3) NOT NULL,
  `file_name` VARCHAR(255) NOT NULL,
  `mime_type` VARCHAR(64) NOT NULL,
  `sha256` VARCHAR(64) NOT NULL,
  `byte_size` INT NOT NULL,
  `body` LONGBLOB NOT NULL,
  `analysis_json` LONGTEXT NULL,
  PRIMARY KEY (`id`),
  INDEX `ix_photo_owner_created_id` (`user_id`, `created_at`, `id`),
  CONSTRAINT `fk_photo_snapshot_user` FOREIGN KEY (`user_id`) REFERENCES `Learning_DB`.`user_information` (`id`)
) ENGINE = InnoDB;

CREATE TABLE IF NOT EXISTS `Learning_DB`.`sparky_link_snapshots` (
  `id` VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  `user_id` INT NOT NULL,
  `date_a` DATE NOT NULL,
  `date_b` DATE NOT NULL,
  `insight` LONGTEXT NOT NULL,
  `concepts` LONGTEXT NOT NULL,
  `created_at` DATETIME NOT NULL,
  PRIMARY KEY (`id`),
  INDEX `idx_sparky_snapshots_user_created_id` (`user_id`, `created_at`, `id`),
  CONSTRAINT `fk_sparky_snapshot_user` FOREIGN KEY (`user_id`) REFERENCES `Learning_DB`.`user_information` (`id`)
) ENGINE = InnoDB;
