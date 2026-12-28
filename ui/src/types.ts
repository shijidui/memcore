export type Lang = "en" | "zh";
export type ThemeMode = "system" | "light" | "dark";
export type NavTab = "memories" | "profile" | "settings";
export type SearchMode = "explicit" | "hook";
export type ClientStatus = "connected" | "partial" | "not_connected";

export interface HealthData {
  daemon: "online" | "offline" | "disabled";
  index: boolean;
  pending_git_tx: boolean;
  idle_seconds: number;
}

export interface DoctorCheck {
  name: string;
  status: "PASS" | "WARN" | "FAIL";
  code: string;
  metrics: Record<string, number | boolean | string>;
  hint_key: string;
}

export interface OverviewData {
  checks: DoctorCheck[];
  counts: { PASS: number; WARN: number; FAIL: number };
  pending_proposals: number;
  working_count: number;
  git: { is_git_repo: boolean; enabled: boolean; auto_commit: boolean; auto_push: boolean };
  sync_pending: boolean;
  pending_git_tx: boolean;
  vault_stats: {
    active_memories: number;
    superseded_memories: number;
    retracted_memories: number;
    total_memories: number;
    entities_count: number;
    pending_proposals: number;
    working_count: number;
  };
  capabilities: {
    ingest_enabled: boolean;
    ingest_sources: string[];
    llm_enabled: boolean;
    llm_configured: boolean;
    git_enabled: boolean;
    git_auto_commit: boolean;
    git_auto_push: boolean;
    daemon_enabled: boolean;
    model_installed: boolean;
  };
  clients: {
    antigravity: ClientStatus;
    codex: ClientStatus;
    claude: ClientStatus;
  };
}

export interface MemoryItem {
  mem_id: string;
  doc_date: string;
  doc_path?: string;
  memory_type?: string;
  status: "active" | "superseded" | "retracted" | "expired";
  title?: string;
  fact?: string;
  entity_ids?: string[];
  superseded_by?: string;
  superseded_at?: string;
  retracted_at?: string;
  body_redacted?: boolean;
  fused?: number;
  vec_sim?: number;
  bm25_norm?: number;
}

export interface BrowseData {
  items: MemoryItem[];
  total_filtered: number;
  has_more: boolean;
  next_cursor: string;
  date_bounds?: { min: string; max: string };
  facets: {
    status: { active: number; superseded: number; retracted: number };
    types: Record<string, number>;
    entities: { entity_id: string; count: number }[];
  };
  upstream: Record<string, string[]>;
  downstream: Record<string, string[]>;
}

export interface SearchTrace {
  mode: string;
  skip_reason: string;
  reranker_used: boolean;
  policy_pruned: number;
  elapsed_ms: number;
  query_tokens: string[];
  query_entities: string[];
  cwd_entities: string[];
  cwd_unmatched?: boolean;
  daemon_protocol_mismatch?: boolean;
}

export interface SearchData {
  hits: MemoryItem[];
  mode: SearchMode;
  empty_reason: "" | "privacy" | "no_index" | "index_unsynced" | "policy_blocked" | "no_match" | "daemon_timeout";
  degraded_reason: "" | "daemon_timeout" | "daemon_protocol_mismatch";
  uncertain: boolean;
  uncertainty_reason: "" | "unmatched_identifier" | "weak_grounding";
  cwd_unmatched: boolean;
  trace: SearchTrace;
}

export interface TimelineData {
  items: MemoryItem[];
  upstream: Record<string, string[]>;
  downstream: Record<string, string[]>;
}

export interface ProposalItem {
  proposal_id: string;
  index: number;
  content: string;
  evidence: string;
  rationale: string;
  risk: string;
}

export interface ProfileSection {
  section: number;
  heading: string;
  title: string;
  verified_at: string;
  editable: boolean;
  body: string;
}

export interface ProfileData {
  text: string;
  pending_count: number;
  profile_sha256: string;
  proposals: ProposalItem[];
  sections: ProfileSection[];
}

export interface WorkingData {
  text: string;
  items: {
    item_id: string;
    section: string;
    topic: string;
    status: string;
    entity_ids: string[];
    updated_at: string;
  }[];
}

export interface ForgetPreviewData {
  ok: boolean;
  impact_only: boolean;
  target: { mem_id: string; doc_path: string; status: string; source_span: string };
  replacement_chain: {
    upstream: { mem_id: string; doc_path: string; status: string }[];
    downstream: { mem_id: string; doc_path: string; status: string }[];
  };
  same_source: { mem_id: string; doc_path: string; status: string; source_keys: string[] }[];
  possible_references: {
    working: { item_id: string; topic: string; matched_by: string[] }[];
    profile_proposals: { index: number; line: number; matched_by: string[] }[];
  };
  target_sha256: string;
  impact_digest: string;
}

export interface UndoRecord {
  tx_id: string;
  mem_id: string;
  doc_path: string;
  ts: string;
  undone: boolean;
  undone_at: string;
}
