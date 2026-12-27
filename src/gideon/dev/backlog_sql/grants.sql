-- Re-run on every migrate (idempotent): roles created later (e.g. gideon_rw) get their grants on the next migrate. Read/write only, no delete (items are dropped, never deleted).
DO $g$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_rw') THEN
        GRANT USAGE ON SCHEMA gideon TO gideon_rw;
        GRANT SELECT, INSERT, UPDATE ON gideon.backlog, gideon.backlog_ops TO gideon_rw;
        GRANT SELECT ON gideon.schema_migrations TO gideon_rw;
        IF to_regclass('gideon.catalog_item') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON gideon.catalog_item TO gideon_rw;
        END IF;
        IF to_regclass('gideon.knowledge') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE ON gideon.knowledge, gideon.knowledge_ops TO gideon_rw;
        END IF;
        IF to_regclass('gideon.secret') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE ON gideon.secret TO gideon_rw;
        END IF;
        IF to_regclass('gideon.dispatch_park') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON gideon.dispatch_park TO gideon_rw;
        END IF;
        IF to_regclass('gideon.dispatch_current') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON gideon.dispatch_queue, gideon.dispatch_flag TO gideon_rw;
            GRANT SELECT, UPDATE ON gideon.dispatch_current TO gideon_rw;
            GRANT SELECT, INSERT ON gideon.dispatch_mode, gideon.dispatch_history, gideon.dispatch_event TO gideon_rw;
            GRANT USAGE ON SEQUENCE gideon.dispatch_history_id_seq, gideon.dispatch_event_id_seq TO gideon_rw;
        END IF;
        IF to_regclass('gideon.school_content') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE ON gideon.school_content TO gideon_rw;
            GRANT USAGE ON SEQUENCE gideon.school_content_id_seq TO gideon_rw;
        END IF;
        IF to_regclass('gideon.voice_clip') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON gideon.voice_clip TO gideon_rw;
            GRANT USAGE ON SEQUENCE gideon.voice_clip_id_seq TO gideon_rw;
        END IF;
        IF to_regclass('gideon.idle_item') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE ON gideon.idle_item TO gideon_rw;
        END IF;
        IF to_regclass('gideon.idle_ask') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE ON gideon.idle_ask, gideon.idle_convo TO gideon_rw;
        END IF;
        IF to_regclass('gideon.invest_trade') IS NOT NULL THEN
            GRANT SELECT, INSERT ON gideon.invest_trade TO gideon_rw;
        END IF;
        IF to_regclass('gideon.msgentry_claim') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON gideon.msgentry_claim TO gideon_rw;
        END IF;
        IF to_regclass('gideon.msg_queue') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON gideon.msg_queue TO gideon_rw;
            GRANT USAGE ON SEQUENCE gideon.msg_queue_id_seq TO gideon_rw;
        END IF;
        IF to_regclass('gideon.inbox_msg') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE ON gideon.inbox_msg TO gideon_rw;
            GRANT USAGE ON SEQUENCE gideon.inbox_msg_id_seq TO gideon_rw;
        END IF;
        IF to_regclass('gideon.model_tier') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE ON gideon.model_tier, gideon.model_tier_log TO gideon_rw;
            GRANT USAGE ON SEQUENCE gideon.model_tier_log_id_seq TO gideon_rw;
            GRANT DELETE ON gideon.model_tier TO gideon_rw;   -- undoing a "first-time setting" = delete the override row
        END IF;
        IF to_regclass('gideon.model_order') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE ON gideon.model_order, gideon.model_catalog TO gideon_rw;
        END IF;
        IF to_regclass('gideon.convo_turn') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE ON gideon.convo_turn, gideon.convo_tool_result, gideon.convo_summary, gideon.convo_fact TO gideon_rw;
            GRANT USAGE ON SEQUENCE gideon.convo_turn_id_seq, gideon.convo_tool_result_id_seq, gideon.convo_fact_id_seq TO gideon_rw;
        END IF;
        IF to_regclass('gideon.finding') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE ON gideon.finding TO gideon_rw;
        END IF;
        IF to_regclass('gideon.school_routine') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE ON gideon.school_routine TO gideon_rw;
            GRANT USAGE ON SEQUENCE gideon.school_routine_id_seq TO gideon_rw;
        END IF;
        IF to_regclass('gideon.muse_turn') IS NOT NULL THEN
            GRANT SELECT, INSERT ON gideon.muse_turn TO gideon_rw;
            GRANT USAGE ON SEQUENCE gideon.muse_turn_id_seq TO gideon_rw;
        END IF;
        IF to_regclass('gideon_graph.thread') IS NOT NULL THEN
            -- checkpoints (tables created by migration 0032, owner gideon_admin): gideon_rw reads / writes rows; checkpoint_migrations read-only (open_pg checks the version with it)
            GRANT USAGE ON SCHEMA gideon_graph TO gideon_rw;
            GRANT SELECT, INSERT, UPDATE, DELETE ON gideon_graph.checkpoints, gideon_graph.checkpoint_blobs,
                  gideon_graph.checkpoint_writes, gideon_graph.thread TO gideon_rw;
            GRANT SELECT ON gideon_graph.checkpoint_migrations TO gideon_rw;
        END IF;
        IF to_regclass('gideon.deals_offer') IS NOT NULL THEN
            GRANT SELECT, INSERT, UPDATE ON gideon.deals_offer, gideon.deals_source, gideon.deals_history, gideon.deals_node TO gideon_rw;
            GRANT USAGE ON SEQUENCE gideon.deals_offer_id_seq, gideon.deals_source_id_seq, gideon.deals_history_id_seq TO gideon_rw;
        END IF;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_ro') THEN
        GRANT USAGE ON SCHEMA gideon TO gideon_ro;
        GRANT SELECT ON gideon.backlog, gideon.backlog_ops, gideon.schema_migrations TO gideon_ro;
        IF to_regclass('gideon.catalog_item') IS NOT NULL THEN
            GRANT SELECT ON gideon.catalog_item TO gideon_ro;
        END IF;
        IF to_regclass('gideon.knowledge') IS NOT NULL THEN
            GRANT SELECT ON gideon.knowledge, gideon.knowledge_ops TO gideon_ro;
        END IF;
        IF to_regclass('gideon.dispatch_park') IS NOT NULL THEN
            GRANT SELECT ON gideon.dispatch_park TO gideon_ro;
        END IF;
        IF to_regclass('gideon.dispatch_current') IS NOT NULL THEN
            GRANT SELECT ON gideon.dispatch_mode, gideon.dispatch_queue, gideon.dispatch_flag, gideon.dispatch_current,
                            gideon.dispatch_history, gideon.dispatch_event TO gideon_ro;
        END IF;
        IF to_regclass('gideon.school_content') IS NOT NULL THEN
            GRANT SELECT ON gideon.school_content TO gideon_ro;
        END IF;
        IF to_regclass('gideon.voice_clip') IS NOT NULL THEN
            GRANT SELECT ON gideon.voice_clip TO gideon_ro;
        END IF;
        IF to_regclass('gideon.idle_item') IS NOT NULL THEN
            GRANT SELECT ON gideon.idle_item TO gideon_ro;
        END IF;
        IF to_regclass('gideon.invest_trade') IS NOT NULL THEN
            GRANT SELECT ON gideon.invest_trade TO gideon_ro;
        END IF;
        IF to_regclass('gideon.inbox_msg') IS NOT NULL THEN
            GRANT SELECT ON gideon.inbox_msg TO gideon_ro;
        END IF;
        IF to_regclass('gideon.model_tier') IS NOT NULL THEN
            GRANT SELECT ON gideon.model_tier, gideon.model_tier_log TO gideon_ro;
        END IF;
        IF to_regclass('gideon.model_order') IS NOT NULL THEN
            GRANT SELECT ON gideon.model_order, gideon.model_catalog TO gideon_ro;
        END IF;
        IF to_regclass('gideon.convo_turn') IS NOT NULL THEN
            GRANT SELECT ON gideon.convo_turn, gideon.convo_tool_result, gideon.convo_summary, gideon.convo_fact TO gideon_ro;
        END IF;
        IF to_regclass('gideon.finding') IS NOT NULL THEN
            GRANT SELECT ON gideon.finding TO gideon_ro;
        END IF;
        IF to_regclass('gideon.school_routine') IS NOT NULL THEN
            GRANT SELECT ON gideon.school_routine TO gideon_ro;
        END IF;
        IF to_regclass('gideon.muse_turn') IS NOT NULL THEN
            GRANT SELECT ON gideon.muse_turn TO gideon_ro;
        END IF;
        IF to_regclass('gideon_graph.thread') IS NOT NULL THEN
            GRANT USAGE ON SCHEMA gideon_graph TO gideon_ro;
            GRANT SELECT ON ALL TABLES IN SCHEMA gideon_graph TO gideon_ro;
        END IF;
        IF to_regclass('gideon.deals_offer') IS NOT NULL THEN
            GRANT SELECT ON gideon.deals_offer, gideon.deals_source, gideon.deals_history, gideon.deals_node TO gideon_ro;
        END IF;
    END IF;
END
$g$;
