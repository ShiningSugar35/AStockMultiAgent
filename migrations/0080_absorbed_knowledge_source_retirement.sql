-- Absorbed methods are served by the self-contained audited registry. The retirement
-- service verifies surviving consumers before deleting obsolete source pipeline rows.

-- Finalized direct skills and retired registry releases.
DROP TRIGGER IF EXISTS trg_knowledge_direct_final_skill_frozen_delete;
DROP TRIGGER IF EXISTS trg_knowledge_direct_final_source_ref_frozen_delete;
DROP TRIGGER IF EXISTS trg_knowledge_direct_shadow_bundle_frozen_delete;
DROP TRIGGER IF EXISTS trg_knowledge_direct_review_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_skill_release_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_skill_member_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_zhihu_visual_asset_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_zhihu_visual_placement_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_zhihu_visual_ocr_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_zhihu_visual_classification_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_zhihu_visual_context_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_zhihu_visual_rebuild_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_zhihu_visual_packet_no_delete;

-- Visual distillation runs and releases.
DROP TRIGGER IF EXISTS trg_knowledge_visual_skill_run_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_visual_skill_candidate_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_visual_skill_no_skill_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_visual_skill_review_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_visual_skill_release_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_visual_skill_member_no_delete;

-- Semantic skill distillation.
DROP TRIGGER IF EXISTS trg_knowledge_semantic_skill_run_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_semantic_skill_group_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_semantic_skill_group_candidate_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_semantic_skill_review_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_semantic_skill_release_no_delete;
DROP TRIGGER IF EXISTS trg_knowledge_semantic_skill_member_no_delete;

-- Semantic admission overlays.
DROP TRIGGER IF EXISTS trg_semantic_admission_run_no_delete;
DROP TRIGGER IF EXISTS trg_semantic_admission_skill_no_delete;
DROP TRIGGER IF EXISTS trg_semantic_admission_mapping_no_delete;
DROP TRIGGER IF EXISTS trg_semantic_admission_decision_no_delete;
DROP TRIGGER IF EXISTS trg_semantic_admission_release_no_delete;
DROP TRIGGER IF EXISTS trg_semantic_admission_member_no_delete;
