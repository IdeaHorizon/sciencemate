"use client";

import { Suspense, useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { Plus, X } from "lucide-react";
import { useAuth } from "@/features/auth";
import { ProjectsList } from "@/features/projects";
import { WhereItLives } from "@/features/projects/WhereItLives";
import { ProjectRootFolder } from "@/features/projects/ProjectRootFolder";
import { RemoteRuntimeUpdate, useRemoteRuntime } from "@/features/update/RemoteRuntimeUpdate";
import { otherHomes } from "@/features/projects/homes";
import { useCreateProject } from "@/features/projects/hooks/useProjects";
import {
  APPROVAL_MODE_LABEL, DEFAULT_OPERATION_MODE, MODE_HINT, MODE_LABEL, OPERATION_MODES, type OperationMode,
} from "@/lib/operation-mode";
import { changeProjectRuntime } from "@/lib/remote-runtime";
import { Button } from "@/shared/ui";
import { useT } from "@/shared/i18n";

const INITIAL_FORM = {
  name: "",
  description: "",
  research_domain: "",
  operation_mode: DEFAULT_OPERATION_MODE,
  //: 放在哪：空串 = 本机。**默认必须是空的** —— 一个只想在自己电脑上开个课题的人
  //: 不该先回答"你属于哪个组织"。
  home: "",
  root_folder: null as string | null,
};

function ProjectsContent() {
  const t = useT();
  const router = useRouter();
  const query = useSearchParams();
  const { ready } = useAuth();
  const shouldCreate = query.get("create") === "1";
  const createProject = useCreateProject();
  const [open, setOpen] = useState(false);
  const [addingHome, setAddingHome] = useState(false);
  const AddAHome = otherHomes.Adder;
  const [form, setForm] = useState(INITIAL_FORM);
  const runtime = useRemoteRuntime(open ? form.home : "");
  const needsResearchUpdate = runtime.data?.supports_continuous_research === false;
  const unsupported = (mode: OperationMode) => (runtime.unsupported && mode === "unattended")
    || (needsResearchUpdate && mode === "continuous_research");
  const invalidMode = unsupported(form.operation_mode);
  const showCompatibilityHint = (runtime.unsupported || needsResearchUpdate) && !runtime.updating;
  const blocked = !ready || runtime.checking || runtime.updating || invalidMode;

  useEffect(() => {
    if (shouldCreate) setOpen(true);
  }, [shouldCreate]);

  const dismiss = () => {
    setOpen(false);
    if (shouldCreate) router.replace("/projects");
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (blocked || createProject.isPending) return;
    const created = await createProject.mutateAsync({
      ...form,
      root_folder: form.home && !form.home.startsWith("remote:") ? undefined : form.root_folder?.trim() || undefined,
      description: form.description.trim() || undefined,
      research_domain: form.research_domain.trim() || undefined,
    }).catch(() => undefined);
    // The mutation displays the server's error; keep the form and chosen path for retry.
    if (!created) return;
    setForm(INITIAL_FORM);
    setOpen(false);
    if (shouldCreate) router.replace(created.href);
    else router.push(created.href);
  };

  return (
    <div className="page projects-page">
      <header className="page-header">
        <div>
          <h1 className="page-title">{t({ zh: "项目", en: "Projects" })}</h1>
          <p className="page-subtitle">{t({ zh: "每个项目是一个独立的研究工作区，包含会话、证据和成果。", en: "Each project is a research workspace that holds its sessions, evidence and outputs." })}</p>
        </div>
        <Button variant="primary" size="md" iconLeft={<Plus size={15} />} onClick={() => setOpen(true)}>{t({ zh: "新建项目", en: "New project" })}</Button>
      </header>
      <ProjectsList onCreate={() => setOpen(true)} />

      {addingHome && AddAHome && (
        <div className="project-create-backdrop" role="presentation"
             onMouseDown={(event) => { if (event.target === event.currentTarget) setAddingHome(false); }}>
          <section className="project-create-panel org-panel" role="dialog" aria-modal="true">
            <AddAHome
              onCancel={() => setAddingHome(false)}
              onHeld={(held) => { setAddingHome(false); setForm((f) => ({ ...f, home: held.id })); }}
            />
          </section>
        </div>
      )}

      {open && (
        <div className="project-create-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) dismiss(); }}>
          <section className="project-create-panel" role="dialog" aria-modal="true" aria-labelledby="new-project-title">
            <header>
              <div><span>{t({ zh: "研究工作区", en: "Research workspace" })}</span><h2 id="new-project-title">{t({ zh: "新建项目", en: "New project" })}</h2><p>{t({ zh: "只需填写项目名称。创建后会自动打开第一个会话。", en: "Only a project name is required. Your first session will open automatically." })}</p></div>
              <button type="button" onClick={dismiss} aria-label={t({ zh: "关闭", en: "Close" })}><X size={16} /></button>
            </header>
            <form className="project-create-form" onSubmit={submit}>
              <label><span>{t({ zh: "项目名称", en: "Project name" })}</span><input required autoFocus maxLength={300} value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} placeholder={t({ zh: "例如：翼型转捩预测", en: "e.g. Robust interatomic potentials" })} /></label>
              <label><span>{t({ zh: "研究方向", en: "Research domain" })}</span><input value={form.research_domain} onChange={(e) => setForm({ ...form, research_domain: e.target.value })} placeholder={t({ zh: "流体力学", en: "Materials science" })} /></label>
              <label><span>{t({ zh: "研究说明", en: "Research brief" })}</span><textarea rows={4} value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} placeholder={t({ zh: "想解决什么问题、有什么限制、希望得到什么结果。", en: "Describe the question, constraints and desired result." })} /></label>
              <WhereItLives value={form.home}
                            onChange={(home) => setForm({ ...form, ...changeProjectRuntime(home) })}
                            onAddOne={() => setAddingHome(true)} />
              <RemoteRuntimeUpdate runtime={runtime} surface="project" />
              {(!form.home || form.home.startsWith("remote:")) && <ProjectRootFolder key={form.home} value={form.root_folder}
                serverId={form.home || undefined}
                onChange={(root_folder) => setForm((current) => ({ ...current, root_folder }))}
                disabled={createProject.isPending} />}
              <label htmlFor="project-approval-mode">
                <span>{t(APPROVAL_MODE_LABEL)}</span>
                <select
                  id="project-approval-mode"
                  aria-describedby={showCompatibilityHint ? "project-approval-compatibility project-approval-hint" : "project-approval-hint"}
                  value={form.operation_mode}
                  onChange={(e) => setForm({ ...form, operation_mode: e.target.value as OperationMode })}
                >
                  {OPERATION_MODES.map(value => <option key={value} value={value}
                    disabled={unsupported(value)}>{t(MODE_LABEL[value])}</option>)}
                </select>
                {showCompatibilityHint && <small id="project-approval-compatibility" role="status">
                  {t(runtime.unsupported
                    ? { zh: "请更新远程后端以使用「无人值守」和「持续科研」。", en: "Update the server to use Unattended or Continuous research." }
                    : { zh: "请更新远程后端以使用「持续科研」。", en: "Update the server to use Continuous research." })}
                </small>}
                <small id="project-approval-hint" aria-live="polite">{!invalidMode && t(MODE_HINT[form.operation_mode])}</small>
              </label>
              <div className="project-create-actions">
                <Button type="button" variant="ghost" size="sm" onClick={dismiss}>{t({ zh: "取消", en: "Cancel" })}</Button>
                <Button type="submit" variant="primary" size="sm" disabled={blocked} loading={createProject.isPending}>
                  {runtime.updating ? t({ zh: "后端更新中…", en: "Updating server…" }) : t({ zh: "创建并打开", en: "Create and open" })}
                </Button>
              </div>
            </form>
          </section>
        </div>
      )}
    </div>
  );
}

export default function ProjectsPage() {
  return <Suspense fallback={null}><ProjectsContent /></Suspense>;
}
