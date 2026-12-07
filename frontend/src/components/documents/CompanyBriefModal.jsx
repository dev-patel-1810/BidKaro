import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { BookOpen, FileText, RefreshCw, Save, Sparkles } from "lucide-react";

import { api } from "../../lib/api";
import { useToast } from "../../contexts/ToastContext";
import { Button } from "../ui/Button";
import { Modal } from "../ui/Modal";
import { Textarea } from "../ui/Field";
import { Badge } from "../ui/Badge";
import { Spinner } from "../ui/Spinner";
import { formatDate } from "../../lib/utils";
import { currentLocale } from "../../i18n";
import {
  BRIEF_ROLES,
  BRIEF_ROLE_GUIDE,
  briefCounts,
  briefIsStored,
  briefPayload,
  briefVersion,
  draftFromPayload,
  payloadFromDraft,
} from "../../lib/brief";

function RoleField({ role, value, onChange }) {
  const { t } = useTranslation();
  return (
    <div className="rounded-xl border border-navy-100 p-3 dark:border-navy-800">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm font-semibold text-navy-900 dark:text-white">
          {t(`documents.brief.roles.${role}`)}
        </p>
        <span className="text-[11px] muted">
          {t("documents.brief.termCount", {
            count: value.split(/\r?\n/).filter((line) => line.trim()).length,
          })}
        </span>
      </div>
      <p className="mt-0.5 text-[11px] leading-5 muted">
        {t(BRIEF_ROLE_GUIDE[role])}
      </p>
      <Textarea
        className="mt-2"
        rows={4}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        placeholder={t("documents.brief.onePerLine")}
        aria-label={t(`documents.brief.roles.${role}`)}
      />
    </div>
  );
}

function ProjectList({ projects }) {
  const { t } = useTranslation();
  if (!projects?.length) {
    return <p className="text-xs muted">{t("documents.brief.noProjects")}</p>;
  }
  return (
    <ul className="space-y-2">
      {projects.map((project, index) => (
        <li
          key={`${project.title}-${index}`}
          className="rounded-lg border border-navy-100 p-2.5 dark:border-navy-800"
        >
          <p className="text-xs font-semibold text-navy-900 dark:text-white">
            {project.title}
          </p>
          <p className="mt-0.5 text-[11px] muted">
            {[project.work_family, project.client].filter(Boolean).join(" · ")}
          </p>
          {project.evidence ? (
            <p className="mt-1 border-l-2 border-teal-300 pl-2 text-[11px] italic leading-5 text-navy-700 dark:border-teal-700 dark:text-navy-200">
              &ldquo;{project.evidence}&rdquo;
            </p>
          ) : null}
          {project.page_index ? (
            <p className="mt-0.5 text-[10px] muted">
              {t("documents.brief.page", { page: project.page_index })}
            </p>
          ) : null}
        </li>
      ))}
    </ul>
  );
}

function CertificationList({ certifications }) {
  const { t } = useTranslation();
  if (!certifications?.length) {
    return <p className="text-xs muted">{t("documents.brief.noCertifications")}</p>;
  }
  return (
    <ul className="space-y-2">
      {certifications.map((item, index) => (
        <li
          key={`${item.title}-${index}`}
          className="rounded-lg border border-navy-100 p-2.5 dark:border-navy-800"
        >
          <p className="text-xs font-semibold text-navy-900 dark:text-white">
            {item.title}
          </p>
          <p className="mt-0.5 text-[11px] muted">
            {[item.document_type, item.issuer].filter(Boolean).join(" · ")}
          </p>
          <p className="mt-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300">
            {t("documents.brief.certificationNote")}
          </p>
        </li>
      ))}
    </ul>
  );
}

function LearnedNote({ data, onGenerate, generating, loading }) {
  const { t } = useTranslation();
  const digest = data?.digest || null;
  const decisions = data?.decisions || [];
  const pending = data?.pending || { new: 0, expired: 0 };
  const paragraphs = (digest?.text || "").split(/\n{2,}/).filter(Boolean);

  if (loading && !data) {
    return (
      <div className="flex items-center gap-2 py-6 text-sm muted">
        <Spinner />
        {t("documents.digest.loading")}
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          {digest ? (
            <Badge tone="teal">
              {t("documents.digest.version", { version: digest.version })}
            </Badge>
          ) : (
            <Badge tone="amber">{t("documents.digest.title")}</Badge>
          )}
          {digest?.generated_at ? (
            <span className="text-[11px] muted">
              {t("documents.digest.generatedAt", {
                date: formatDate(digest.generated_at, currentLocale()),
              })}
            </span>
          ) : null}
        </div>
        <Button
          variant="outline"
          size="sm"
          onClick={onGenerate}
          loading={generating}
          disabled={!data?.feedback_enabled}
        >
          <Sparkles className="h-3.5 w-3.5" />
          {digest
            ? t("documents.digest.regenerate")
            : t("documents.digest.generate")}
        </Button>
      </div>

      <p className="text-[11px] leading-5 muted">{t("documents.digest.subtitle")}</p>

      {data && !data.feedback_enabled ? (
        <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-100">
          {t("documents.digest.disabled")}
        </p>
      ) : null}

      {!digest ? (
        <p className="rounded-lg border border-navy-100 px-3 py-3 text-sm muted dark:border-navy-800">
          {decisions.length
            ? t("documents.digest.empty")
            : t("documents.digest.noDecisions")}
        </p>
      ) : (
        <div className="space-y-2 rounded-xl border border-navy-100 bg-navy-50/40 p-3 dark:border-navy-800 dark:bg-navy-950/30">
          {paragraphs.map((paragraph, index) => (
            <p
              key={index}
              className="text-xs leading-6 text-navy-800 dark:text-navy-100"
            >
              {paragraph}
            </p>
          ))}
        </div>
      )}

      <div className="flex flex-wrap gap-2 text-[11px]">
        {pending.new ? (
          <span className="rounded-full bg-amber-100 px-2 py-0.5 font-medium text-amber-900 dark:bg-amber-950 dark:text-amber-200">
            {t("documents.digest.pendingNew", { count: pending.new })}
          </span>
        ) : null}
        {pending.expired ? (
          <span className="rounded-full bg-navy-100 px-2 py-0.5 font-medium text-navy-700 dark:bg-navy-800 dark:text-navy-200">
            {t("documents.digest.pendingExpired", { count: pending.expired })}
          </span>
        ) : null}
      </div>

      <div>
        <p className="mb-2 text-sm font-semibold text-navy-900 dark:text-white">
          {t("documents.digest.decisions")}
        </p>
        {!decisions.length ? (
          <p className="text-xs muted">{t("documents.digest.emptyDecisions")}</p>
        ) : (
          <ul className="space-y-2">
            {decisions.map((item) => (
              <li
                key={`${item.tender_id}-${item.verdict}`}
                className="rounded-lg border border-navy-100 p-2.5 dark:border-navy-800"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="min-w-0 flex-1 text-xs font-semibold text-navy-900 dark:text-white">
                    {item.title}
                  </p>
                  <Badge tone={item.verdict === "relevant" ? "green" : "navy"}>
                    {item.verdict === "relevant"
                      ? t("documents.digest.kept")
                      : t("documents.digest.setAside")}
                  </Badge>
                </div>
                <p className="mt-0.5 text-[11px] muted">
                  {t("documents.digest.phrase", { phrase: item.phrase })}
                  {item.decided_at
                    ? ` · ${t("documents.digest.decided", {
                        date: formatDate(item.decided_at, currentLocale()),
                      })}`
                    : ""}
                </p>
              </li>
            ))}
          </ul>
        )}
      </div>

      <p className="text-[11px] leading-5 muted">
        {t("documents.digest.expiry", { days: data?.expiry_days ?? 0 })}
      </p>
      <p className="text-[11px] leading-5 muted">{t("documents.digest.note")}</p>
    </div>
  );
}

export function CompanyBriefModal({ open, onClose, onChanged }) {
  const { t } = useTranslation();
  const toast = useToast();
  const [entry, setEntry] = useState(null);
  const [draft, setDraft] = useState(null);
  const [versions, setVersions] = useState([]);
  const [digest, setDigest] = useState(null);
  const [digestLoading, setDigestLoading] = useState(false);
  const [tab, setTab] = useState("edit");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [generating, setGenerating] = useState(false);
  const [generatingNote, setGeneratingNote] = useState(false);
  const [activatingId, setActivatingId] = useState(null);

  const loadVersions = useCallback(async () => {
    try {
      const data = await api.get("/company/brief/versions");
      setVersions(data.items || []);
    } catch {
      setVersions([]);
    }
  }, []);

  const loadDigest = useCallback(async () => {
    setDigestLoading(true);
    try {
      const data = await api.get("/company/digest");
      setDigest(data);
    } catch {
      setDigest(null);
    } finally {
      setDigestLoading(false);
    }
  }, []);

  const applyEntry = useCallback((data) => {
    setEntry(data);
    const payload = briefPayload(data);
    setDraft(payload ? draftFromPayload(payload) : null);
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const [brief, versionData] = await Promise.all([
        api.get("/company/brief"),
        api.get("/company/brief/versions").catch(() => ({ items: [] })),
      ]);
      applyEntry(brief);
      setVersions(versionData.items || []);
    } catch (err) {
      setError(err.message === "NETWORK_ERROR" ? t("errors.network") : err.message);
    } finally {
      setLoading(false);
    }
  }, [applyEntry, t]);

  useEffect(() => {
    if (!open) return;
    setTab("edit");
    load();
    loadDigest();
  }, [open, load, loadDigest]);

  const payload = briefPayload(entry);
  const counts = briefCounts(payload);
  const stored = briefIsStored(entry);
  const version = briefVersion(entry);

  const save = async () => {
    if (!draft) return;
    setSaving(true);
    try {
      const data = await api.post("/company/brief", {
        payload: payloadFromDraft(draft, payload),
      });
      applyEntry(data);
      await loadVersions();
      toast.success(t("documents.brief.saved"));
      onChanged?.();
    } catch (err) {
      toast.error(err.message === "NETWORK_ERROR" ? t("errors.network") : err.message);
    } finally {
      setSaving(false);
    }
  };

  const generate = async () => {
    setGenerating(true);
    try {
      const data = await api.post("/company/brief/generate", {});
      applyEntry(data);
      await loadVersions();
      toast.success(t("documents.brief.generated"));
      onChanged?.();
    } catch (err) {
      toast.error(
        err.message === "NETWORK_ERROR"
          ? t("errors.network")
          : err.message || t("documents.brief.generateFailed"),
      );
    } finally {
      setGenerating(false);
    }
  };

  const generateNote = async () => {
    setGeneratingNote(true);
    try {
      const data = await api.post("/company/digest/generate", {});
      setDigest(data);
      const reopened = Number(data?.reopened || 0);
      if (reopened) {
        // A new note re-opens the answers written under the old one. Kick the
        // bounded re-check; it is best-effort, because the note is already
        // saved and the comparison will re-judge on its next pass anyway.
        api.post("/discovery/similarity", {}).catch(() => {});
      }
      const message = reopened
        ? `${t("documents.digest.generated")} ${t(
            reopened === 1
              ? "documents.digest.reopenedOne"
              : "documents.digest.reopened",
            { count: reopened },
          )}`
        : t("documents.digest.generated");
      toast.success(message);
      onChanged?.();
    } catch (err) {
      toast.error(
        err.message === "NETWORK_ERROR"
          ? t("errors.network")
          : err.message || t("documents.digest.failed"),
      );
    } finally {
      setGeneratingNote(false);
    }
  };

  const activate = async (id) => {
    setActivatingId(id);
    try {
      const data = await api.post(`/company/brief/versions/${id}/activate`, {});
      applyEntry(data);
      await loadVersions();
      toast.success(t("documents.brief.activated"));
      onChanged?.();
    } catch (err) {
      toast.error(
        err.message === "NETWORK_ERROR"
          ? t("errors.network")
          : err.message || t("documents.brief.activateFailed"),
      );
    } finally {
      setActivatingId(null);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={t("documents.brief.title")}
      description={t("documents.brief.subtitle")}
      size="lg"
      footer={
        <>
          <Button variant="outline" onClick={onClose} disabled={saving}>
            {t("common.cancel")}
          </Button>
          {tab === "edit" ? (
            <Button onClick={save} loading={saving} disabled={!draft || generating}>
              <Save className="h-4 w-4" />
              {t("documents.brief.save")}
            </Button>
          ) : null}
        </>
      }
    >
      {loading ? (
        <div className="flex items-center gap-2 py-8 text-sm muted">
          <Spinner />
          {t("documents.brief.loading")}
        </div>
      ) : error ? (
        <div className="flex flex-col items-start gap-3 rounded-xl border border-red-200 bg-red-50 p-4 dark:border-red-900 dark:bg-red-950/40 sm:flex-row sm:items-center sm:justify-between">
          <p className="text-sm text-red-700 dark:text-red-200">{error}</p>
          <Button variant="outline" size="sm" onClick={load}>
            {t("common.retry")}
          </Button>
        </div>
      ) : !payload || !draft ? (
        <p className="text-sm muted">{t("documents.brief.empty")}</p>
      ) : (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <Badge tone={stored ? "teal" : "amber"}>
                {stored
                  ? t("documents.brief.stored", { version })
                  : t("documents.brief.preview")}
              </Badge>
              <span className="text-xs muted">
                {t(
                  `documents.brief.sources.${entry?.brief?.source_kind || "derived"}`,
                  { defaultValue: entry?.brief?.source_kind || "derived" },
                )}
              </span>
            </div>
            <Button
              variant="outline"
              size="sm"
              onClick={generate}
              loading={generating}
              disabled={saving}
            >
              <Sparkles className="h-3.5 w-3.5" />
              {t("documents.brief.generate")}
            </Button>
          </div>

          {!stored ? (
            <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-100">
              {t("documents.brief.previewNote")}
            </p>
          ) : (
            <p className="text-[11px] leading-5 muted">
              {t("documents.brief.generateNote")}
            </p>
          )}

          <div className="flex gap-1 rounded-xl border border-navy-100 bg-white p-1 dark:border-navy-800 dark:bg-navy-900">
            {["edit", "versions", "learned"].map((item) => (
              <button
                key={item}
                type="button"
                onClick={() => setTab(item)}
                className={
                  tab === item
                    ? "flex-1 rounded-lg bg-teal-50 px-3 py-1.5 text-xs font-semibold text-teal-800 dark:bg-teal-950 dark:text-teal-200"
                    : "flex-1 rounded-lg px-3 py-1.5 text-xs font-medium text-navy-500 hover:bg-navy-50 dark:hover:bg-navy-800"
                }
              >
                {t(`documents.brief.tabs.${item}`)}
              </button>
            ))}
          </div>

          {tab === "edit" ? (
            <div className="space-y-3">
              <div>
                <p className="mb-1.5 text-sm font-medium text-navy-800 dark:text-navy-100">
                  {t("documents.brief.summary")}
                </p>
                <Textarea
                  rows={3}
                  value={draft.summary}
                  onChange={(event) =>
                    setDraft((current) => ({ ...current, summary: event.target.value }))
                  }
                  placeholder={t("documents.brief.summaryPlaceholder")}
                />
              </div>

              <div className="grid gap-3 sm:grid-cols-2">
                {BRIEF_ROLES.map((role) => (
                  <RoleField
                    key={role}
                    role={role}
                    value={draft[role]}
                    onChange={(value) =>
                      setDraft((current) => ({ ...current, [role]: value }))
                    }
                  />
                ))}
              </div>

              <div className="grid gap-3 sm:grid-cols-2">
                <div className="rounded-xl border border-navy-100 p-3 dark:border-navy-800">
                  <p className="flex items-center gap-1.5 text-sm font-semibold text-navy-900 dark:text-white">
                    <BookOpen className="h-4 w-4 text-teal-700 dark:text-teal-300" />
                    {t("documents.brief.projects")}
                  </p>
                  <div className="mt-2">
                    <ProjectList projects={payload.projects} />
                  </div>
                </div>
                <div className="rounded-xl border border-navy-100 p-3 dark:border-navy-800">
                  <p className="flex items-center gap-1.5 text-sm font-semibold text-navy-900 dark:text-white">
                    <FileText className="h-4 w-4 text-navy-500" />
                    {t("documents.brief.certifications")}
                  </p>
                  <div className="mt-2">
                    <CertificationList certifications={payload.certifications} />
                  </div>
                </div>
              </div>

              <p className="text-[11px] muted">
                {t("documents.brief.counts", {
                  core: counts.core,
                  adjacent: counts.adjacent,
                  support: counts.support,
                  generic: counts.generic,
                })}
              </p>
            </div>
          ) : tab === "versions" ? (
            <div className="space-y-2">
              {!versions.length ? (
                <p className="text-sm muted">{t("documents.brief.noVersions")}</p>
              ) : (
                versions.map((item) => (
                  <div
                    key={item.id}
                    className="flex flex-col gap-2 rounded-xl border border-navy-100 p-3 dark:border-navy-800 sm:flex-row sm:items-center sm:justify-between"
                  >
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <p className="text-sm font-semibold text-navy-900 dark:text-white">
                          {t("documents.brief.stored", { version: item.version })}
                        </p>
                        {item.is_current ? (
                          <Badge tone="green">{t("documents.brief.current")}</Badge>
                        ) : null}
                        <span className="text-[11px] muted">
                          {t(`documents.brief.sources.${item.source_kind}`, {
                            defaultValue: item.source_kind,
                          })}
                        </span>
                      </div>
                      {item.summary ? (
                        <p className="mt-1 line-clamp-2 text-xs muted">{item.summary}</p>
                      ) : null}
                      <p className="mt-1 text-[11px] muted">
                        {t("documents.brief.versionMeta", {
                          core: item.counts?.core ?? 0,
                          adjacent: item.counts?.adjacent ?? 0,
                          support: item.counts?.support ?? 0,
                          generic: item.counts?.generic ?? 0,
                        })}
                        {item.created_at
                          ? ` · ${formatDate(item.created_at, currentLocale())}`
                          : ""}
                      </p>
                    </div>
                    {!item.is_current ? (
                      <Button
                        variant="outline"
                        size="sm"
                        className="shrink-0"
                        onClick={() => activate(item.id)}
                        loading={activatingId === item.id}
                        disabled={activatingId !== null && activatingId !== item.id}
                      >
                        <RefreshCw className="h-3.5 w-3.5" />
                        {t("documents.brief.activate")}
                      </Button>
                    ) : null}
                  </div>
                ))
              )}
            </div>
          ) : (
            <LearnedNote
              data={digest}
              onGenerate={generateNote}
              generating={generatingNote}
              loading={digestLoading}
            />
          )}
        </div>
      )}
    </Modal>
  );
}
