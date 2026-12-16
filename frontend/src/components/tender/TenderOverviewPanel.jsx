import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  Banknote,
  CalendarClock,
  ChevronDown,
  ClipboardList,
  FileText,
  Landmark,
  Building2,
  MapPin,
  Radio,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  ShieldQuestion,
  Timer,
} from "lucide-react";

import { api } from "../../lib/api";
import { currentLocale } from "../../i18n";
import { useToast } from "../../contexts/ToastContext";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { Card, CardContent, CardHeader, CardTitle } from "../ui/Card";
import { Skeleton } from "../ui/Spinner";
import { cn, formatDate, formatDateTime } from "../../lib/utils";
import { tenderDeadline, tenderReference, tenderTitle } from "../../lib/tender";

/* ------------------------------------------------------------------ */
/* Values                                                              */
/* ------------------------------------------------------------------ */

/** The portal writes money as text: "1,00,000.00", "NA", or nothing. */
function parseMoney(value) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  const cleaned = String(value).replace(/[₹,\s]/g, "");
  if (!/^-?\d+(\.\d+)?$/.test(cleaned)) return null;
  const number = Number(cleaned);
  return Number.isFinite(number) ? number : null;
}

function formatMoney(value, locale) {
  const number = parseMoney(value);
  if (number === null) return null;
  return new Intl.NumberFormat(locale, {
    style: "currency",
    currency: "INR",
    maximumFractionDigits: number % 1 === 0 ? 0 : 2,
  }).format(number);
}

/**
 * The detail dates arrive as `2026-12-21 15:00:00+05:30`, which is not ISO and
 * is parsed differently by different engines. One `T` makes it unambiguous.
 */
function portalDate(value) {
  if (!value) return null;
  const date = new Date(String(value).replace(" ", "T"));
  return Number.isNaN(date.getTime()) ? null : date;
}

function daysUntil(date) {
  if (!date) return null;
  return Math.floor((date.getTime() - Date.now()) / 86_400_000);
}

/** `||` is the portal's separator in an organisation chain, not part of a name. */
function chainSegments(chain) {
  return String(chain || "")
    .split("||")
    .map((part) => part.trim())
    .filter(Boolean);
}

/* ------------------------------------------------------------------ */
/* Presentation                                                        */
/* ------------------------------------------------------------------ */

/**
 * A value the portal did not state. Never a blank and never a zero: a dashed
 * outline is the one style on the page that means "we do not know".
 */
function Stated({ value, className }) {
  const { t } = useTranslation();
  if (value === null || value === undefined || value === "") {
    return (
      <span
        className={cn(
          "rounded border border-dashed border-navy-300 px-1.5 py-0.5 text-xs italic text-navy-400 dark:border-navy-600",
          className,
        )}
      >
        {t("tenders.overview.notStated")}
      </span>
    );
  }
  return <span className={className}>{value}</span>;
}

function Stat({ label, value, hint, tone }) {
  return (
    <div className="rounded-xl border border-navy-100 bg-navy-50/60 p-3 dark:border-navy-800 dark:bg-navy-800/40">
      <p className="text-[10px] font-bold uppercase tracking-wide text-navy-400">{label}</p>
      <p
        className={cn(
          "mt-1 text-base font-semibold tabular-nums",
          tone === "red"
            ? "text-red-700 dark:text-red-300"
            : tone === "amber"
              ? "text-amber-700 dark:text-amber-300"
              : "text-navy-900 dark:text-white",
        )}
      >
        {value}
      </p>
      {hint ? <p className="mt-0.5 text-[11px] text-navy-400">{hint}</p> : null}
    </div>
  );
}

function Field({ label, children }) {
  return (
    <div>
      <p className="text-[10px] font-bold uppercase tracking-wide text-navy-400">{label}</p>
      <p className="mt-0.5 text-sm leading-6 text-navy-700 dark:text-navy-200">{children}</p>
    </div>
  );
}

/**
 * A card that is collapsed by default and says its own answer in one line, so
 * the page can be read without opening anything.
 */
function Section({ icon: Icon, title, summary, children, defaultOpen = false, tone }) {
  return (
    <Card>
      <details open={defaultOpen} className="group">
        <summary className="flex cursor-pointer list-none items-start gap-3 p-4 [&::-webkit-details-marker]:hidden">
          <span
            className={cn(
              "flex h-8 w-8 shrink-0 items-center justify-center rounded-lg",
              tone === "red"
                ? "bg-red-50 text-red-700 dark:bg-red-950 dark:text-red-300"
                : "bg-teal-50 text-teal-700 dark:bg-teal-950 dark:text-teal-300",
            )}
          >
            <Icon className="h-4 w-4" />
          </span>
          <span className="min-w-0 flex-1">
            <span className="block text-sm font-semibold text-navy-900 dark:text-white">{title}</span>
            {summary ? (
              <span className="mt-0.5 block truncate text-xs text-navy-500 dark:text-navy-400">
                {summary}
              </span>
            ) : null}
          </span>
          <ChevronDown className="mt-1 h-4 w-4 shrink-0 text-navy-400 transition-transform group-open:rotate-180" />
        </summary>
        <CardContent className="space-y-4 border-t border-navy-100 pt-4 dark:border-navy-800">
          {children}
        </CardContent>
      </details>
    </Card>
  );
}

/* ------------------------------------------------------------------ */
/* The radar                                                           */
/* ------------------------------------------------------------------ */

const AXES = [
  "profile_fit",
  "requirements_verified",
  "evidence_coverage",
  "document_readiness",
];

/**
 * Four honest ratios on four spokes.
 *
 * Two rules keep the shape from lying:
 *
 * * only a measured ratio gets a radius — a criterion with no requirement, no
 *   mandatory item or no cover table is drawn as a hollow marker on the outer
 *   ring, never at zero, because zero reads as "you fail";
 * * the closed area is drawn across measured axes only, so a page with two
 *   measured criteria shows a line, not a confident shape.
 */
function MatchRadar({ dimensions, measured }) {
  const { t } = useTranslation();
  const size = 190;
  const center = size / 2;
  const radius = 58;

  const scores = useMemo(() => {
    const found = new Map((dimensions || []).map((item) => [item.key, item]));
    return AXES.map((key) => {
      const dimension = found.get(key);
      return {
        key,
        label: t(`tenders.overview.axes.${key}`),
        score: dimension ? Math.max(0, Math.min(100, Number(dimension.score) || 0)) : 0,
        measured: Boolean(measured[key]),
      };
    });
  }, [dimensions, measured, t]);

  const point = (index, ratio) => {
    const angle = (Math.PI * 2 * index) / AXES.length - Math.PI / 2;
    return [center + Math.cos(angle) * radius * ratio, center + Math.sin(angle) * radius * ratio];
  };

  const measuredScores = scores.filter((item) => item.measured);
  const polygon = measuredScores
    .map((item) => point(scores.indexOf(item), item.score / 100).map((n) => n.toFixed(1)).join(","))
    .join(" ");
  const canFill = measuredScores.length >= 3;

  return (
    <div className="relative">
      <svg
        viewBox={`0 0 ${size} ${size}`}
        className="mx-auto h-[190px] w-[190px]"
        role="img"
        aria-label={t("tenders.overview.radarTitle")}
      >
        {[0.25, 0.5, 0.75, 1].map((ratio) => (
          <polygon
            key={ratio}
            points={AXES.map((_, index) => point(index, ratio).join(",")).join(" ")}
            fill="none"
            stroke="currentColor"
            className="text-navy-200 dark:text-navy-700"
            strokeWidth="0.6"
          />
        ))}
        {AXES.map((_, index) => {
          const [x, y] = point(index, 1);
          return (
            <line
              key={index}
              x1={center}
              y1={center}
              x2={x}
              y2={y}
              stroke="currentColor"
              className="text-navy-200 dark:text-navy-700"
              strokeWidth="0.6"
            />
          );
        })}
        {canFill ? (
          <polygon
            points={polygon}
            className="fill-teal-500/20 stroke-teal-600 dark:stroke-teal-300"
            strokeWidth="1.4"
          />
        ) : null}
        {scores.map((item, index) => {
          if (item.measured) {
            const [x, y] = point(index, Math.max(0.02, item.score / 100));
            return <circle key={item.key} cx={x} cy={y} r="2.6" className="fill-teal-600 dark:fill-teal-300" />;
          }
          // Unknown is never zero: the marker sits on the outer ring, hollow.
          const [x, y] = point(index, 1);
          return (
            <circle
              key={item.key}
              cx={x}
              cy={y}
              r="3"
              fill="none"
              strokeDasharray="2 2"
              className="stroke-navy-400"
              strokeWidth="1.2"
            />
          );
        })}
        {scores.map((item, index) => {
          const [x, y] = point(index, 1.3);
          const anchor = Math.abs(x - center) < 6 ? "middle" : x > center ? "start" : "end";
          return (
            <text
              key={`${item.key}-label`}
              x={x}
              y={y}
              textAnchor={anchor}
              dominantBaseline="middle"
              className="fill-navy-500 text-[7.5px] font-semibold dark:fill-navy-300"
            >
              {item.label}
            </text>
          );
        })}
      </svg>
      {!measuredScores.length ? (
        <p className="px-2 pb-1 text-center text-[11px] italic text-navy-400">
          {t("tenders.overview.radarEmpty")}
        </p>
      ) : null}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* The panel                                                           */
/* ------------------------------------------------------------------ */

function fitTone(bucket) {
  if (bucket === "strong") return "green";
  if (bucket === "possible") return "amber";
  return "neutral";
}

function gateTone(status) {
  if (status === "pass") return "green";
  if (status === "fail") return "red";
  return "amber";
}

function GateIcon({ status }) {
  if (status === "pass") return <ShieldCheck className="h-3.5 w-3.5" />;
  if (status === "fail") return <ShieldAlert className="h-3.5 w-3.5" />;
  return <ShieldQuestion className="h-3.5 w-3.5" />;
}

export function TenderOverviewPanel({ tender, tenderId, onOpenTab }) {
  const { t } = useTranslation();
  const toast = useToast();
  const locale = currentLocale();

  const [detail, setDetail] = useState(null);
  const [assessment, setAssessment] = useState(null);
  const [loading, setLoading] = useState(true);
  const [requesting, setRequesting] = useState(false);
  const [waiting, setWaiting] = useState(false);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const loadDetail = useCallback(async () => {
    const data = await api.get(`/tenders/${tenderId}/detail`);
    if (mounted.current) setDetail(data);
    return data;
  }, [tenderId]);

  useEffect(() => {
    let active = true;
    setLoading(true);
    Promise.allSettled([
      api.get(`/tenders/${tenderId}/detail`),
      api.get(`/tenders/${tenderId}/assessment`),
    ])
      .then(([detailResult, assessmentResult]) => {
        if (!active) return;
        if (detailResult.status === "fulfilled") setDetail(detailResult.value);
        if (assessmentResult.status === "fulfilled") setAssessment(assessmentResult.value);
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [tenderId]);

  // A requested detail read is bounded and quick. Poll while it is outstanding
  // and stop on the first stored answer, so the panel fills itself in without a
  // spinner the reader has to watch.
  useEffect(() => {
    if (!waiting) return undefined;
    const timer = setInterval(async () => {
      try {
        const data = await loadDetail();
        if (data?.stored) setWaiting(false);
      } catch {
        setWaiting(false);
      }
    }, 4000);
    return () => clearInterval(timer);
  }, [waiting, loadDetail]);

  const readDetail = async () => {
    setRequesting(true);
    try {
      const result = await api.post(`/tenders/${tenderId}/detail`, {});
      if (result?.reason) {
        toast.error(result.reason);
        return;
      }
      toast.success(t("tenders.overview.provenance.queued"));
      setWaiting(true);
    } catch (err) {
      toast.error(
        err.message === "NETWORK_ERROR" ? t("errors.network") : err.message || t("errors.generic"),
      );
    } finally {
      setRequesting(false);
    }
  };

  const content = detail?.content || null;
  const work = content?.work || {};
  const money = content?.emd || {};
  const fees = content?.fees || {};
  const dates = content?.dates || {};
  const portal = content?.portal || {};
  const authority = content?.authority || {};
  const flags = content?.flags || {};
  const covers = content?.covers || [];
  const files = detail?.files || [];
  const corrigenda = content?.corrigendums || [];

  const relevance = tender?.relevance || null;
  const bucket = relevance?.bucket || "hidden";
  const eligibility = assessment?.eligibility || null;
  const counts = assessment?.counts || {};
  const score = assessment?.score || null;

  const closing =
    tenderDeadline(tender) || portalDate(dates.bid_submission_end)?.toISOString() || null;
  const closingDate = closing ? new Date(closing) : null;
  const days = daysUntil(closingDate);

  const title = work.description || tenderTitle(tender);
  const category = [work.product_category, work.product_sub_category].filter(Boolean).join(" → ");
  const chain = chainSegments(portal.organisation_chain || tender?.organisation_chain);
  const org = chain.length ? chain[chain.length - 1] : tender?.authority || "";

  const value = formatMoney(tender?.value_amount, locale);
  const emd = formatMoney(money.amount, locale);
  const fee = formatMoney(fees.total_tender_fee || fees.tender_fee, locale);

  const measured = {
    profile_fit: Boolean(relevance && relevance.tier),
    requirements_verified: Number(counts.total || 0) > 0,
    evidence_coverage: Number(counts.mandatory_gating || 0) > 0,
    document_readiness: covers.length > 0 || Number(portal.no_of_covers || 0) > 0,
  };

  const checklistDone = Math.max(
    0,
    Number(counts.checklist_total || 0) - Number(counts.checklist_open || 0),
  );

  const closingLabel = !closingDate
    ? t("tenders.overview.notStated")
    : days < 0
      ? t("tenders.overview.closed")
      : days === 0
        ? t("tenders.overview.today")
        : t("tenders.overview.daysLeft", { count: days });

  const timeline = [
    ["published", dates.published || tender?.published_at],
    ["saleStart", dates.document_sale_start],
    ["saleEnd", dates.document_sale_end],
    ["preBid", dates.pre_bid_meeting],
    ["clarificationStart", dates.clarification_start],
    ["clarificationEnd", dates.clarification_end],
    ["submission", dates.bid_submission_end || tender?.closing_at],
    ["opening", dates.bid_opening],
    ["financial", dates.financial_bid_opening],
  ]
    .map(([key, raw]) => [key, portalDate(raw)])
    .filter(([, date]) => Boolean(date));

  if (loading) {
    return (
      <div className="grid gap-5 lg:grid-cols-[1.6fr_1fr]">
        <div className="space-y-4">
          <Skeleton className="h-40 w-full" />
          <Skeleton className="h-28 w-full" />
        </div>
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }

  return (
    <div className="space-y-5">
      {/* The answer to "is this for me", before anything is opened. */}
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={fitTone(bucket)}>
          {t("tenders.overview.fit")}: {t(`tenders.overview.buckets.${bucket}`)}
          {relevance?.score ? ` · ${Math.round(relevance.score)}` : ""}
        </Badge>
        <Badge tone={gateTone(eligibility?.status || "unknown")}>
          <GateIcon status={eligibility?.status || "unknown"} />
          {t("tenders.overview.eligibility")}:{" "}
          {t(`tenders.overview.gate.${eligibility?.status || "unknown"}`)}
        </Badge>
        <Badge tone={days !== null && days < 0 ? "red" : days !== null && days <= 3 ? "amber" : "teal"}>
          <CalendarClock className="h-3.5 w-3.5" />
          {closingLabel}
        </Badge>
        {corrigenda.length ? (
          <Badge tone="amber">
            <Radio className="h-3.5 w-3.5" />
            {t("tenders.overview.corrigenda", { count: corrigenda.length })}
          </Badge>
        ) : null}
      </div>

      <div className="grid gap-5 lg:grid-cols-[1.6fr_1fr]">
        <div className="space-y-4">
          <Section
            icon={ClipboardList}
            title={t("tenders.overview.cards.work")}
            summary={title}
            defaultOpen
          >
            <p className="text-sm leading-6 text-navy-800 dark:text-navy-100">
              <Stated value={title} />
            </p>
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label={t("tenders.overview.work.category")}>
                <Stated value={category} />
              </Field>
              <Field label={t("tenders.overview.work.contractType")}>
                <Stated value={work.contract_type || portal.form_of_contract} />
              </Field>
              <Field label={t("tenders.overview.work.period")}>
                <Stated
                  value={
                    work.period_of_work_days
                      ? t("tenders.overview.work.days", { count: work.period_of_work_days })
                      : null
                  }
                />
              </Field>
              <Field label={t("tenders.overview.work.location")}>
                {work.location || tender?.location ? (
                  <span className="inline-flex items-start gap-1.5">
                    <MapPin className="mt-1 h-3.5 w-3.5 shrink-0 text-navy-400" />
                    <span>
                      {work.location || tender?.location}
                      {work.pincode ? ` — ${work.pincode}` : ""}
                    </span>
                  </span>
                ) : (
                  <Stated value={null} />
                )}
              </Field>
            </div>
            <Field label={t("tenders.overview.work.organisation")}>
              {chain.length ? (
                <span className="inline-flex items-start gap-1.5">
                  <Building2 className="mt-1 h-3.5 w-3.5 shrink-0 text-navy-400" />
                  <span>{chain.join(" › ")}</span>
                </span>
              ) : (
                <Stated value={org} />
              )}
            </Field>
          </Section>

          <Section
            icon={Banknote}
            title={t("tenders.overview.cards.money")}
            summary={[value, emd, closingLabel].filter(Boolean).join(" · ")}
            defaultOpen
          >
            <div className="grid gap-3 sm:grid-cols-2">
              <Stat label={t("tenders.overview.money.value")} value={<Stated value={value} />} />
              <Stat
                label={t("tenders.overview.money.emd")}
                value={<Stated value={emd} />}
                hint={
                  money.exemption_allowed ? t("tenders.overview.money.exemption") : undefined
                }
              />
              <Stat label={t("tenders.overview.money.fee")} value={<Stated value={fee} />} />
              <Stat
                label={t("tenders.overview.money.closing")}
                value={closingDate ? formatDateTime(closingDate, locale) : <Stated value={null} />}
                hint={closingDate ? closingLabel : undefined}
                tone={days !== null && days < 0 ? "red" : days !== null && days <= 3 ? "amber" : null}
              />
            </div>
            <Field label={t("tenders.overview.money.validity")}>
              <Stated
                value={
                  work.bid_validity_days
                    ? t("tenders.overview.work.days", { count: work.bid_validity_days })
                    : null
                }
              />
            </Field>
          </Section>

          <Section
            icon={FileText}
            title={t("tenders.overview.cards.submit")}
            summary={t("tenders.overview.submit.summary", {
              covers: covers.length || Number(portal.no_of_covers || 0),
              files: files.length,
            })}
            tone={flags.document_download_blocked ? "red" : undefined}
          >
            <div className="grid gap-3 sm:grid-cols-2">
              <Stat
                label={t("tenders.overview.submit.covers")}
                value={covers.length || portal.no_of_covers || <Stated value={null} />}
              />
              <Stat label={t("tenders.overview.submit.files")} value={files.length} />
            </div>
            {covers.length ? (
              <ul className="space-y-1.5">
                {covers.map((cover) => (
                  <li
                    key={`${cover.cover_no}-${cover.cover_type}`}
                    className="flex items-start gap-2 rounded-lg border border-navy-100 px-3 py-2 text-xs dark:border-navy-800"
                  >
                    <span className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-navy-100 text-[10px] font-bold text-navy-600 dark:bg-navy-800 dark:text-navy-300">
                      {cover.cover_no}
                    </span>
                    <span>
                      <span className="font-semibold text-navy-800 dark:text-navy-100">
                        {cover.cover_type || cover.doc_type}
                      </span>
                      {cover.description ? (
                        <span className="ml-1.5 text-navy-500 dark:text-navy-400">
                          {cover.description}
                        </span>
                      ) : null}
                    </span>
                  </li>
                ))}
              </ul>
            ) : null}
            {flags.document_download_blocked ? (
              <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs font-medium text-amber-900 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-100">
                {t("tenders.overview.submit.blocked")}
              </p>
            ) : null}
            <Field label={t("tenders.overview.submit.checklist")}>
              {Number(counts.checklist_total || 0) ? (
                <button
                  type="button"
                  onClick={() => onOpenTab?.("tasks")}
                  className="text-teal-700 hover:underline dark:text-teal-300"
                >
                  {t("tenders.overview.submit.checklistProgress", {
                    done: checklistDone,
                    total: counts.checklist_total,
                  })}
                </button>
              ) : (
                <span className="text-navy-500">{t("tenders.overview.submit.noChecklist")}</span>
              )}
            </Field>
          </Section>

          <Section
            icon={Timer}
            title={t("tenders.overview.cards.timeline")}
            summary={
              timeline.length
                ? `${formatDate(timeline[timeline.length - 1][1], locale)}`
                : t("tenders.overview.notStated")
            }
          >
            <ol className="relative space-y-3 border-l border-dashed border-navy-200 pl-4 dark:border-navy-700">
              {timeline.map(([key, date]) => (
                <li key={key} className="relative">
                  <span className="absolute -left-[21px] top-1.5 h-2 w-2 rounded-full bg-teal-500" />
                  <p className="text-[10px] font-bold uppercase tracking-wide text-navy-400">
                    {t(`tenders.overview.timeline.${key}`)}
                  </p>
                  <p className="text-sm font-medium text-navy-800 dark:text-navy-100">
                    {formatDateTime(date, locale)}
                  </p>
                </li>
              ))}
            </ol>
          </Section>

          <Section
            icon={Landmark}
            title={t("tenders.overview.cards.identity")}
            summary={[portal.tender_id || tender?.portal_tender_id, tenderReference(tender)]
              .filter(Boolean)
              .join(" · ")}
          >
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label={t("tenders.overview.identity.authority")}>
                <Stated value={tender?.authority} />
              </Field>
              <Field label={t("tenders.overview.identity.officer")}>
                <Stated value={authority.officer} />
              </Field>
              <Field label={t("tenders.overview.identity.reference")}>
                <Stated value={tenderReference(tender) || portal.reference} />
              </Field>
              <Field label={t("tenders.overview.identity.tenderId")}>
                <Stated value={portal.tender_id || tender?.portal_tender_id} />
              </Field>
              <Field label={t("tenders.overview.identity.stage")}>
                <Stated value={portal.stage} />
              </Field>
              <Field label={t("tenders.overview.identity.type")}>
                <Stated value={portal.tender_type} />
              </Field>
              <Field label={t("tenders.overview.identity.category")}>
                <Stated value={portal.tender_category} />
              </Field>
              <Field label={t("tenders.overview.identity.twoStage")}>
                <Stated
                  value={
                    portal.is_two_stage === undefined
                      ? null
                      : portal.is_two_stage
                        ? t("tenders.overview.identity.yes")
                        : t("tenders.overview.identity.no")
                  }
                />
              </Field>
            </div>
            <Field label={t("tenders.overview.identity.address")}>
              <Stated value={authority.address} />
            </Field>
          </Section>

          <Section
            icon={ShieldCheck}
            title={t("tenders.overview.cards.provenance")}
            summary={
              detail?.stored
                ? t("tenders.overview.provenance.detailRead", {
                    date: formatDateTime(detail.fetched_at, locale),
                  })
                : t("tenders.overview.provenance.neverRead")
            }
            tone={detail?.stored ? undefined : "red"}
          >
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label={t("tenders.overview.provenance.detail")}>
                <Stated
                  value={
                    detail?.stored ? formatDateTime(detail.fetched_at, locale) : null
                  }
                />
              </Field>
              <Field label={t("tenders.overview.provenance.listing")}>
                <Stated
                  value={
                    tender?.retrieved_at ? formatDateTime(tender.retrieved_at, locale) : null
                  }
                />
              </Field>
            </div>
            {tender?.source_url ? (
              <a
                href={tender.source_url}
                target="_blank"
                rel="noreferrer noopener"
                className="inline-flex items-center gap-1 break-all text-xs font-semibold text-teal-700 hover:underline dark:text-teal-300"
              >
                {t("tenders.detail.sourceLink")}
              </a>
            ) : null}
            {!detail?.stored ? (
              <div className="flex flex-wrap items-center gap-2">
                <Button variant="outline" size="sm" onClick={readDetail} disabled={requesting || waiting}>
                  <RefreshCw className={cn("h-3.5 w-3.5", (requesting || waiting) && "animate-spin")} />
                  {waiting
                    ? t("tenders.overview.provenance.reading")
                    : t("tenders.overview.provenance.readNow")}
                </Button>
                <span className="text-xs text-navy-500">{t("tenders.overview.provenance.neverReadBody")}</span>
              </div>
            ) : null}
          </Section>
        </div>

        {/* The rail: one small shape, one verdict, nothing else. */}
        <div className="space-y-4 self-start lg:sticky lg:top-4">
          <Card>
            <CardHeader className="pb-1">
              <CardTitle className="text-sm">{t("tenders.overview.radarTitle")}</CardTitle>
            </CardHeader>
            <CardContent className="pt-1">
              <MatchRadar dimensions={score?.dimensions || []} measured={measured} />
              <div className="mt-2 space-y-1.5 border-t border-navy-100 pt-3 dark:border-navy-800">
                <div className="flex items-center justify-between text-xs">
                  <span className="text-navy-500">{t("tenders.overview.gate.pass")}</span>
                  <span className="font-semibold text-emerald-700 dark:text-emerald-300">
                    {eligibility?.pass_count ?? 0}
                  </span>
                </div>
                <div className="flex items-center justify-between text-xs">
                  <span className="text-navy-500">{t("tenders.overview.gate.fail")}</span>
                  <span className="font-semibold text-red-700 dark:text-red-300">
                    {eligibility?.fail_count ?? 0}
                  </span>
                </div>
                <div className="flex items-center justify-between text-xs">
                  <span className="text-navy-500">{t("tenders.overview.gate.unknown")}</span>
                  <span className="font-semibold text-amber-700 dark:text-amber-300">
                    {eligibility?.unknown_count ?? 0}
                  </span>
                </div>
              </div>
              <button
                type="button"
                onClick={() => onOpenTab?.("eligibility")}
                className="mt-3 w-full rounded-lg border border-navy-200 px-3 py-1.5 text-[11px] font-semibold text-navy-700 hover:bg-navy-50 dark:border-navy-700 dark:text-navy-200 dark:hover:bg-navy-800"
              >
                {t("tenders.overview.openEligibility")}
              </button>
            </CardContent>
          </Card>

          {relevance?.reasons?.length ? (
            <Card>
              <CardHeader className="pb-1">
                <CardTitle className="text-sm">{t("tenders.overview.whyTitle")}</CardTitle>
              </CardHeader>
              <CardContent className="pt-1">
                <ul className="space-y-1.5">
                  {relevance.reasons.slice(0, 6).map((reason) => (
                    <li key={reason} className="flex items-start gap-1.5 text-xs text-navy-600 dark:text-navy-300">
                      <span className="mt-1.5 h-1 w-1 shrink-0 rounded-full bg-teal-500" />
                      {reason}
                    </li>
                  ))}
                </ul>
              </CardContent>
            </Card>
          ) : null}
        </div>
      </div>
    </div>
  );
}
