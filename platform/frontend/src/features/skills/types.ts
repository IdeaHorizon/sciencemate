export type LibrarySkill = {
  owner_id: string;
  name: string;
  description: string;
  revision: string;
  revisions: string[];
  revoked?: string[];
  enabled: boolean;
  tools_used: string[];
  files: string[];
  revision_details?: Record<string, Pick<LibrarySkill, "name" | "description" | "revision" | "tools_used" | "files">>;
};

export type SkillBinding = Pick<LibrarySkill, "owner_id" | "name" | "revision" | "enabled"> & {
  nodes: string[];
};

export type SkillNode = { id: string; tools: string[] };
export type SkillsLibrary = { skills: LibrarySkill[]; nodes: SkillNode[] };
export type ProjectSkills = SkillsLibrary & { bindings: SkillBinding[]; revision: string };
export type SkillPreview = LibrarySkill & {
  content: string;
  asset: string;
  binary: boolean;
  truncated: boolean;
};

export type MethodStatus = "pending" | "unverified" | "blocked" | "verified" | "active" | "restricted";
export type MethodAction = "accept" | "reject" | "activate" | "rollback" | "withdraw";
export type Method = {
  id: string;
  revision: string;
  expected_head: string | null;
  head: string | null;
  can_rollback: boolean;
  name: string;
  description: string;
  reasoning: string;
  status: MethodStatus;
  guard: Record<string, string>;
  nodes: string[];
  dependencies: string[];
  reasons: string[];
  proof: { checker: string; cases: number; suite_digest: string } | null;
  diff: string;
  truncated: boolean;
};
export type MethodPage = {
  workspace_id: string | null;
  can_review: boolean;
  items: Method[];
  unavailable: number;
  has_more: boolean;
  total: number;
};
