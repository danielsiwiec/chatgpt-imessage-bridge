-- A random generation prevents an old task or lease from touching a re-created stream.
-- The selector, callback identity/secret and reply bodies are authenticated envelopes.
CREATE TABLE conversation_streams (
  id TEXT PRIMARY KEY NOT NULL,
  generation TEXT UNIQUE NOT NULL,
  packet TEXT NOT NULL,
  created INTEGER NOT NULL,
  live_until INTEGER NOT NULL,
  due INTEGER NOT NULL,
  ticket TEXT UNIQUE,
  deadline INTEGER,
  checked INTEGER,
  fault TEXT,
  endpoint TEXT,
  callback TEXT,
  callback_expires INTEGER,
  registration TEXT,
  CHECK ((ticket IS NULL) = (deadline IS NULL))
);
--> statement-breakpoint
CREATE INDEX conversation_due ON conversation_streams(due);
--> statement-breakpoint
CREATE TABLE reply_batches (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  generation TEXT NOT NULL REFERENCES conversation_streams(generation) ON DELETE CASCADE,
  cursor TEXT NOT NULL UNIQUE,
  packet TEXT,
  detected INTEGER NOT NULL,
  due INTEGER,
  lease TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  first_post INTEGER,
  accepted INTEGER,
  fetched INTEGER,
  started INTEGER,
  outcome TEXT,
  acknowledged INTEGER,
  CHECK ((packet IS NULL) = (acknowledged IS NOT NULL))
);
--> statement-breakpoint
CREATE INDEX conversation_fifo ON reply_batches(generation,acknowledged,seq);
--> statement-breakpoint
CREATE INDEX conversation_notification ON reply_batches(due);
--> statement-breakpoint
CREATE INDEX acknowledged_expiry ON reply_batches(acknowledged);
--> statement-breakpoint
-- An opaque lookup key and scheduling metadata. Only the short-lived
-- foreground job contains a message body or an SMS destination.
CREATE TABLE sms_receipts (
  id TEXT PRIMARY KEY NOT NULL,
  ticket TEXT UNIQUE,
  deadline INTEGER,
  expires INTEGER NOT NULL,
  due INTEGER,
  packet TEXT NOT NULL,
  CHECK ((ticket IS NULL) = (deadline IS NULL))
);
--> statement-breakpoint
CREATE INDEX sms_receipts_due ON sms_receipts(due);
--> statement-breakpoint
CREATE INDEX sms_receipts_expires ON sms_receipts(expires);
