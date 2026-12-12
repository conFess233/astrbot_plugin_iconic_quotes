-- 群典 3.0 升级迁移：软删除回收站、标签、精选、备注、索引补强、投票/竞猜持久化与回执链接。
-- 执行前由 QuoteStorage 自动备份数据库并在事务外临时关闭 foreign_keys，完成后校验外键完整性。

-- 重建 records 表：新增 3.0 字段，并将整表唯一哈希约束升级为仅约束未软删记录的部分唯一索引。
CREATE TABLE records_v3 (
  id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL,
  type TEXT NOT NULL CHECK (type IN ('message', 'forward')),
  content_hash TEXT NOT NULL CHECK (length(content_hash) = 64),
  author_id TEXT,
  recorded_at TEXT NOT NULL,
  source_sent_at TEXT,
  search_text TEXT NOT NULL,
  has_media INTEGER NOT NULL CHECK (has_media IN (0, 1)),
  starred INTEGER NOT NULL DEFAULT 0 CHECK (starred IN (0, 1)),
  starred_at TEXT,
  note TEXT NOT NULL DEFAULT '',
  note_norm TEXT NOT NULL DEFAULT '',
  deleted_at TEXT,
  deleted_by TEXT,
  payload TEXT NOT NULL CHECK (json_valid(payload))
);

INSERT INTO records_v3 (
  id, group_id, type, content_hash, author_id, recorded_at, source_sent_at,
  search_text, has_media, payload
)
SELECT
  id, group_id, type, content_hash, author_id, recorded_at,
  json_extract(payload, '$.source_sent_at'),
  search_text, has_media, payload
FROM records;

DROP TABLE records;
ALTER TABLE records_v3 RENAME TO records;

CREATE UNIQUE INDEX ux_records_active_hash
  ON records (group_id, content_hash) WHERE deleted_at IS NULL;
CREATE INDEX ix_records_group_time ON records (group_id, recorded_at);
CREATE INDEX ix_records_group_active_time ON records (group_id, deleted_at, recorded_at DESC);
CREATE INDEX ix_records_group_starred ON records (group_id, starred, deleted_at);
CREATE INDEX ix_participants_user_involved ON record_participants (user_id, involved);

-- 补齐历史普通消息作者昵称到 record_names，搜索不再现场执行 json_extract。
INSERT OR IGNORE INTO record_names (record_id, name_norm)
SELECT id, lower(trim(json_extract(payload, '$.author.nickname')))
FROM records
WHERE type = 'message'
  AND json_extract(payload, '$.author.nickname') IS NOT NULL
  AND trim(json_extract(payload, '$.author.nickname')) != '';

-- 记录标签表。
CREATE TABLE record_tags (
  record_id TEXT NOT NULL REFERENCES records (id) ON DELETE CASCADE,
  tag TEXT NOT NULL,
  tag_norm TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (record_id, tag_norm)
);
CREATE INDEX ix_record_tags_norm ON record_tags (tag_norm);

-- 表情回应投票持久化表与已触发去重表。
CREATE TABLE reaction_votes (
  group_id TEXT NOT NULL,
  message_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  emoji_id TEXT NOT NULL,
  updated_at REAL NOT NULL,
  PRIMARY KEY (group_id, message_id, user_id, emoji_id)
);
CREATE INDEX ix_reaction_votes_msg ON reaction_votes (group_id, message_id);
CREATE INDEX ix_reaction_votes_updated ON reaction_votes (updated_at);

CREATE TABLE reaction_triggered (
  group_id TEXT NOT NULL,
  message_id TEXT NOT NULL,
  triggered_at REAL NOT NULL,
  PRIMARY KEY (group_id, message_id)
);
CREATE INDEX ix_reaction_triggered_at ON reaction_triggered (triggered_at);

-- 群典猜猜看积分榜。
CREATE TABLE guess_scores (
  group_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  correct INTEGER NOT NULL DEFAULT 0,
  played INTEGER NOT NULL DEFAULT 0,
  streak INTEGER NOT NULL DEFAULT 0,
  best_streak INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (group_id, user_id)
);

-- 机器人发出的回执或群典消息 ID 映射，用于引用快捷撤回与加星。
CREATE TABLE sent_message_links (
  group_id TEXT NOT NULL,
  bot_message_id TEXT NOT NULL,
  record_id TEXT NOT NULL REFERENCES records (id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  operator_id TEXT,
  created_at REAL NOT NULL,
  PRIMARY KEY (group_id, bot_message_id)
);
CREATE INDEX ix_sent_links_created ON sent_message_links (created_at);
