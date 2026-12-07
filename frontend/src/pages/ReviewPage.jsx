import { useCallback, useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { EyeOff, ScanSearch, ShieldCheck, ShieldQuestion, TriangleAlert } from "lucide-react";

import { api } from "../lib/api";
import { useToast } from "../contexts/ToastContext";
import { PageHeader } from "../components/ui/PageHeader";
import { Badge } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { Card, CardContent } from "../components/ui/Card";
import { EmptyState } from "../components/ui/EmptyState";
import { Input } from "../components/ui/Field";
import { Skeleton } from "../components/ui/Spinner";
import { cn, formatDate } from "../lib/utils";
import { currentLocale } from "../i18n";

const LIST_TABS = ["rejected_rules", "rejected_ai", "pending"];
const TABS = [...LIST_TABS, "audit"];
const PAGE_SIZE = 25;

const TAB_ICONS = {
  rejected_rules: ShieldQuestion,
  rejected_ai: EyeOff,
  pending: ScanSearch,
  audit: ShieldCheck,
};

function ReviewCard({ item, onChanged }) {
  const { t } = useTranslation();
  const toast = useToast();
  const [mode, setMode] = useState(null);
  const [phrase, setPhrase] = useState(item.suggested_phrase || "");
  const [rejectPhrase, setRejectPhrase] = useState("");
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    setBusy(true);
    try {
      if (mode === "relevant") {
        await api.post(`/review/${item.id}/relevant`, { phrase });
        toast.success(t("review.markedRelevant"));
      } else {
        await api.post(`/review/${item.id}/not-relevant`, {
          phrase: rejectPhrase.trim() || undefined,
        });
        toast.success(t("review.markedNotRelevant"));
      }
      setMode(null);
      onChanged?.();
    } catch (err) {
      toast.error(
        err.message === "NETWORK_ERROR"
          ? t("errors.network")
          : err.message || t("review.failed"),
      );
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="min-w-0 flex-1">
            <p className="text-sm font-semibold text-navy-900 dark:text-white">
              {item.title || t("review.emptyPage")}
            </p>
            <p className="mt-0.5 text-[11px] muted">
              {[item.authority, item.reference, item.location]
                .filter(Boolean)
                .join(" · ")}
              {item.closing_at
                ? ` · ${formatDate(item.closing_at, currentLocale())}`
                : ""}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge tone={(item.rules_tier ?? 7) <= 3 ? "teal" : "navy"}>
              {t("review.rulesTier", { tier: item.rules_tier ?? item.tier })}
            </Badge>
            <Badge
              tone={
                item.ai_state === "hidden"
                  ? "red"
                  : item.ai_state === "parked"
                    ? "amber"
                    : "neutral"
              }
            >
              {t("review.aiState", {
                state: t(`review.aiStates.${item.ai_state}`, {
                  defaultValue: item.ai_state,
                }),
              })}
            </Badge>
          </div>
        </div>

        {item.matched_terms?.length ? (
          <p className="text-[11px] muted">
            {t("review.matched", { terms: item.matched_terms.join(", ") })}
          </p>
        ) : null}

        {item.reasons?.length ? (
          <ul className="space-y-0.5">
            {item.reasons.slice(0, 3).map((reason, index) => (
              <li key={index} className="text-[11px] leading-5 muted">
                {reason}
              </li>
            ))}
          </ul>
        ) : null}

        {mode === "relevant" ? (
          <div className="rounded-lg border border-teal-200 bg-teal-50/60 p-3 dark:border-teal-900 dark:bg-teal-950/30">
            <p className="text-xs font-semibold text-teal-900 dark:text-teal-100">
              {t("review.relevantTitle")}
            </p>
            <p className="mt-0.5 text-[11px] leading-5 muted">
              {t("review.relevantHint")}
            </p>
            <label className="mt-2 block text-[11px] font-medium text-navy-700 dark:text-navy-200">
              {t("review.phraseLabel")}
              <Input
                className="mt-1"
                value={phrase}
                onChange={(event) => setPhrase(event.target.value)}
                placeholder={t("review.phrasePlaceholder")}
              />
            </label>
            <div className="mt-2 flex flex-wrap gap-2">
              <Button
                size="sm"
                onClick={submit}
                loading={busy}
                disabled={!phrase.trim()}
              >
                {t("review.confirmRelevant")}
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={() => setMode(null)}
                disabled={busy}
              >
                {t("common.cancel")}
              </Button>
            </div>
          </div>
        ) : mode === "not_relevant" ? (
          <div className="rounded-lg border border-red-200 bg-red-50/60 p-3 dark:border-red-900 dark:bg-red-950/30">
            <p className="text-xs font-semibold text-red-900 dark:text-red-100">
              {t("review.notRelevantTitle")}
            </p>
            <p className="mt-0.5 text-[11px] leading-5 muted">
              {t("review.notRelevantHint")}
            </p>
            <label className="mt-2 block text-[11px] font-medium text-navy-700 dark:text-navy-200">
              {t("review.rejectPhraseLabel")}
              <Input
                className="mt-1"
                value={rejectPhrase}
                onChange={(event) => setRejectPhrase(event.target.value)}
                placeholder={t("review.rejectPhrasePlaceholder")}
              />
            </label>
            <div className="mt-2 flex flex-wrap gap-2">
              <Button size="sm" variant="danger" onClick={submit} loading={busy}>
                {t("review.confirmNotRelevant")}
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={() => setMode(null)}
                disabled={busy}
              >
                {t("common.cancel")}
              </Button>
            </div>
          </div>
        ) : (
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" onClick={() => setMode("relevant")}>
              {t("review.relevant")}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              onClick={() => setMode("not_relevant")}
            >
              {t("review.notRelevant")}
            </Button>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

function AuditPanel() {
  const { t } = useTranslation();
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  const run = async () => {
    setLoading(true);
    setError("");
    try {
      setData(await api.get("/review/audit?examples=5"));
    } catch (err) {
      setError(
        err.message === "NETWORK_ERROR"
          ? t("errors.network")
          : err.message || t("review.audit.failed"),
      );
    } finally {
      setLoading(false);
    }
  };

  if (!data && !loading) {
    return (
      <Card>
        <CardContent className="space-y-3">
          <p className="text-sm font-semibold text-navy-900 dark:text-white">
            {t("review.audit.title")}
          </p>
          <p className="text-xs leading-5 muted">
            {t("review.audit.description")}
          </p>
          {error ? (
            <p className="text-xs text-red-700 dark:text-red-300">{error}</p>
          ) : null}
          <Button onClick={run}>{t("review.audit.run")}</Button>
          <p className="text-[11px] leading-5 muted">{t("review.audit.note")}</p>
        </CardContent>
      </Card>
    );
  }

  if (loading && !data) {
    return (
      <Card>
        <CardContent className="space-y-3">
          <p className="text-sm muted">{t("review.audit.running")}</p>
          <Skeleton className="h-24 w-full" />
        </CardContent>
      </Card>
    );
  }

  const funnel = data.funnel || {};
  const tiers = funnel.by_tier || {};
  const states = data.ai?.states || {};
  const prefilterOk = (data.prefilter?.lost ?? 0) === 0;
  const aiOk = (data.ai?.hidden_with_yes ?? 0) === 0;
  const rows = [
    ["corpus", funnel.corpus_total],
    ["open", funnel.open],
    ["prefilter", funnel.prefilter_kept],
    ["gate", funnel.gate_visible],
    ["afterAi", funnel.visible_after_ai],
  ];

  return (
    <div className="space-y-3">
      <Card>
        <CardContent className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-sm font-semibold text-navy-900 dark:text-white">
              {t("review.audit.funnelTitle")}
            </p>
            <Button variant="outline" size="sm" onClick={run} loading={loading}>
              {t("common.refresh")}
            </Button>
          </div>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-5">
            {rows.map(([key, value]) => (
              <div
                key={key}
                className="rounded-lg border border-navy-100 px-3 py-2 dark:border-navy-800"
              >
                <p className="text-[10px] uppercase tracking-wide muted">
                  {t(`review.audit.${key}`)}
                </p>
                <p className="text-lg font-semibold text-navy-900 dark:text-white">
                  {value ?? 0}
                </p>
              </div>
            ))}
          </div>
          <div className="grid gap-2 sm:grid-cols-2">
            <div>
              <p className="mb-1 text-[11px] font-semibold muted">
                {t("review.audit.tiersTitle")}
              </p>
              <div className="flex flex-wrap gap-1.5">
                {Object.entries(tiers).map(([tier, count]) => (
                  <Badge key={tier} tone={Number(tier) <= 3 ? "teal" : "navy"}>
                    {t("review.audit.tier", { tier })} · {count}
                  </Badge>
                ))}
              </div>
            </div>
            <div>
              <p className="mb-1 text-[11px] font-semibold muted">
                {t("review.audit.statesTitle")}
              </p>
              <div className="flex flex-wrap gap-1.5">
                {Object.entries(states).map(([state, count]) => (
                  <Badge key={state} tone={state === "hidden" ? "red" : "neutral"}>
                    {t("review.audit.state", { state })} · {count}
                  </Badge>
                ))}
              </div>
            </div>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardContent className="space-y-2">
          <p className="text-sm font-semibold text-navy-900 dark:text-white">
            {t("review.audit.proofTitle")}
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <Badge tone={prefilterOk ? "green" : "red"}>
              {prefilterOk ? t("review.audit.ok") : t("review.audit.broken")}
            </Badge>
            <p className="text-[11px] leading-5 muted">
              {t("review.audit.prefilterProof")}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Badge tone={aiOk ? "green" : "red"}>
              {aiOk ? t("review.audit.ok") : t("review.audit.broken")}
            </Badge>
            <p className="text-[11px] leading-5 muted">
              {t("review.audit.aiProof")}
            </p>
          </div>
          {data.brief ? (
            <p className="pt-1 text-[11px] leading-5 muted">
              {t("review.audit.briefTitle")}:{" "}
              {data.brief.stored
                ? t("review.audit.briefMeta", {
                    version: data.brief.version,
                    core: data.brief.counts?.core ?? 0,
                    adjacent: data.brief.counts?.adjacent ?? 0,
                    support: data.brief.counts?.support ?? 0,
                    generic: data.brief.counts?.generic ?? 0,
                  })
                : t("review.audit.briefDerived")}
            </p>
          ) : null}
          <p className="text-[11px] leading-5 muted">{t("review.audit.note")}</p>
        </CardContent>
      </Card>
    </div>
  );
}

export function ReviewPage() {
  const { t } = useTranslation();
  const [status, setStatus] = useState("checking");
  const [tab, setTab] = useState(TABS[0]);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [offset, setOffset] = useState(0);

  useEffect(() => {
    let active = true;
    api
      .get("/review/status")
      .then(() => active && setStatus("ready"))
      .catch((err) => {
        if (!active) return;
        setStatus(err?.status === 404 ? "off" : "error");
      });
    return () => {
      active = false;
    };
  }, []);

  const load = useCallback(
    async ({ append = false } = {}) => {
      if (status !== "ready") return;
      setLoading(true);
      setError("");
      try {
        const next = append ? offset + PAGE_SIZE : 0;
        const body = await api.get(
          `/review?tab=${tab}&limit=${PAGE_SIZE}&offset=${next}`,
        );
        setOffset(next);
        setData((current) =>
          append
            ? {
                ...body,
                items: [...(current?.items || []), ...(body.items || [])],
              }
            : body,
        );
      } catch (err) {
        setError(
          err.message === "NETWORK_ERROR"
            ? t("errors.network")
            : err.message || t("errors.generic"),
        );
      } finally {
        setLoading(false);
      }
    },
    [offset, status, t, tab],
  );

  useEffect(() => {
    if (status !== "ready" || tab === "audit") return;
    setData(null);
    setOffset(0);
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [status, tab]);

  const counts = data?.counts || {};
  const items = data?.items || [];
  const hasMore = items.length < (data?.total || 0);

  const counter = useMemo(
    () =>
      t("review.counts", {
        hidden: counts.rejected_rules ?? 0,
        ai: counts.rejected_ai ?? 0,
        pending: counts.pending ?? 0,
      }),
    [counts, t],
  );

  if (status === "off") {
    return (
      <div className="space-y-6">
        <PageHeader title={t("review.title")} description={t("review.subtitle")} />
        <Card>
          <CardContent>
            <EmptyState
              icon={EyeOff}
              title={t("review.disabledTitle")}
              description={t("review.disabledBody")}
            />
          </CardContent>
        </Card>
      </div>
    );
  }

  if (status === "checking") {
    return (
      <div className="space-y-6">
        <PageHeader title={t("review.title")} description={t("review.subtitle")} />
        <Skeleton className="h-32 w-full" />
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("review.title")}
        description={t("review.subtitle")}
        actions={
          tab !== "audit" ? (
            <Button
              variant="outline"
              size="sm"
              onClick={() => load()}
              loading={loading && Boolean(items.length)}
            >
              {t("common.refresh")}
            </Button>
          ) : null
        }
      />

      <div className="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] leading-5 text-amber-900 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-100">
        {t("review.note")}
      </div>

      <div className="flex flex-wrap items-center gap-1.5 rounded-xl border border-navy-100 bg-white p-1 dark:border-navy-800 dark:bg-navy-900">
        {TABS.map((key) => {
          const Icon = TAB_ICONS[key];
          return (
            <button
              key={key}
              type="button"
              onClick={() => setTab(key)}
              className={cn(
                "flex flex-1 items-center justify-center gap-1.5 rounded-lg px-3 py-2 text-xs font-semibold transition",
                tab === key
                  ? "bg-teal-50 text-teal-800 dark:bg-teal-950 dark:text-teal-200"
                  : "text-navy-500 hover:bg-navy-50 dark:hover:bg-navy-800",
              )}
            >
              <Icon className="h-3.5 w-3.5" />
              {t(`review.tabs.${key}`)}
              {counts[key] ? (
                <span className="rounded-full bg-white px-1.5 text-[10px] font-bold text-navy-700 dark:bg-navy-950 dark:text-navy-100">
                  {counts[key]}
                </span>
              ) : null}
            </button>
          );
        })}
      </div>

      {tab !== "audit" ? (
        <>
          <p className="text-[11px] leading-5 muted">
            {t(`review.tabHints.${tab}`)}
          </p>
          <p className="text-[11px] font-medium muted">{counter}</p>
        </>
      ) : null}

      {tab === "audit" ? (
        <AuditPanel />
      ) : (
        <>
          {error ? (
            <div className="flex items-center justify-between gap-4 rounded-xl border border-red-200 bg-red-50 p-4 dark:border-red-900 dark:bg-red-950/40">
              <div className="flex items-start gap-2">
                <TriangleAlert className="mt-0.5 h-4 w-4 text-red-600" />
                <p className="text-sm text-red-700 dark:text-red-200">{error}</p>
              </div>
              <Button variant="outline" size="sm" onClick={() => load()}>
                {t("common.retry")}
              </Button>
            </div>
          ) : null}

          {loading && !items.length ? (
            <div className="space-y-2">
              <Skeleton className="h-32 w-full" />
              <Skeleton className="h-32 w-full" />
            </div>
          ) : items.length ? (
            <div className="space-y-2">
              {items.map((item) => (
                <ReviewCard key={item.id} item={item} onChanged={() => load()} />
              ))}
              {hasMore ? (
                <div className="flex justify-center pt-2">
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => load({ append: true })}
                    loading={loading}
                  >
                    {t("review.loadMore")}
                  </Button>
                </div>
              ) : null}
            </div>
          ) : (
            <Card>
              <CardContent>
                <EmptyState
                  icon={TAB_ICONS[tab]}
                  title={t("review.emptyPage")}
                  description={t(`review.tabHints.${tab}`)}
                />
              </CardContent>
            </Card>
          )}
        </>
      )}
    </div>
  );
}
