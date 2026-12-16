import { useEffect, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import {
  ArrowLeft,
  Ban,
  CalendarClock,
  CalendarPlus,
  ExternalLink,
  FileText,
  ShieldCheck,
  TriangleAlert,
} from "lucide-react";

import { api } from "../lib/api";
import { currentLocale } from "../i18n";
import { useToast } from "../contexts/ToastContext";
import { Button } from "../components/ui/Button";
import { Card, CardContent } from "../components/ui/Card";
import { EmptyState } from "../components/ui/EmptyState";
import { Badge, StatusBadge } from "../components/ui/Badge";
import { Skeleton } from "../components/ui/Spinner";
import { SimilarityEvidence } from "../components/tender/SimilarityEvidence";
import { TenderDocumentsPanel } from "../components/tender/TenderDocumentsPanel";
import { TenderOverviewPanel } from "../components/tender/TenderOverviewPanel";
import { TenderRequirementsPanel } from "../components/tender/TenderRequirementsPanel";
import { TenderChangesPanel } from "../components/tender/TenderChangesPanel";
import {
  TenderEligibilityPanel,
  TenderLegalPanel,
  TenderScorePanel,
  TenderTasksPanel,
} from "../components/tender/TenderAssessmentPanels";
import { formatDate } from "../lib/utils";
import {
  matchedTerms,
  tenderDeadline,
  tenderReference,
  tenderStatus,
  tenderTitle,
} from "../lib/tender";

const TABS = [
  "overview",
  "requirements",
  "documents",
  "score",
  "eligibility",
  "compliance",
  "legal",
  "changes",
  "tasks",
  "obligations",
];

export function TenderDetailPage() {
  const { t } = useTranslation();
  const toast = useToast();
  const { tenderId } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const activeTab = TABS.includes(searchParams.get("tab")) ? searchParams.get("tab") : "overview";
  const [tender, setTender] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [requirementsKey, setRequirementsKey] = useState(0);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError("");
    api
      .get(`/tenders/${tenderId}`)
      .then((data) => {
        if (active) setTender(data);
      })
      .catch((err) => {
        if (active) setError(err.status === 404 ? "not_found" : err.message);
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [tenderId]);

  if (loading) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-8 w-52" />
        <Skeleton className="h-40 w-full" />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }

  if (error || !tender) {
    return (
      <Card>
        <CardContent className="py-12">
          <EmptyState
            icon={TriangleAlert}
            title={t("tenders.notFound")}
            description={error === "not_found" ? t("tenders.notFoundBody") : error}
            action={
              <Link
                to="/app/tenders"
                className="inline-flex items-center gap-2 rounded-xl border border-navy-200 px-4 py-2 text-sm font-semibold text-navy-700 hover:bg-navy-50 dark:border-navy-700 dark:text-navy-200 dark:hover:bg-navy-800"
              >
                <ArrowLeft className="h-4 w-4" />
                {t("tenders.title")}
              </Link>
            }
          />
        </CardContent>
      </Card>
    );
  }

  if (tenderStatus(tender) === "terminated") {
    // The portal says the current bidding cycle is over. Its authority,
    // reference, value, deadline, documents and assessment belong to a cycle
    // that no longer exists, so none of them is shown here.
    return (
      <div className="space-y-5">
        <div className="flex items-center gap-2 text-xs muted">
          <Link to="/app/tenders" className="hover:text-teal-700">
            {t("tenders.detail.breadcrumb")}
          </Link>
        </div>
        <Card>
          <CardContent className="flex flex-col items-start gap-4 py-8 sm:flex-row sm:items-center">
            <span className="flex h-12 w-12 shrink-0 items-center justify-center rounded-xl bg-amber-50 text-amber-700 dark:bg-amber-950 dark:text-amber-300">
              <Ban className="h-6 w-6" />
            </span>
            <div>
              <h1 className="text-xl font-semibold tracking-tight text-navy-900 dark:text-white sm:text-2xl">
                {t("tenders.terminated.title")}
              </h1>
              <p className="mt-2 text-sm muted">
                {t("tenders.terminated.message")}
              </p>
            </div>
          </CardContent>
        </Card>
      </div>
    );
  }

  const openTab = (tab) => setSearchParams({ tab });

  const downloadCalendar = async () => {
    try {
      await api.download(`/calendar/tender/${tenderId}.ics`, `bidkaro-tender-${tenderId}.ics`);
    } catch (err) {
      toast.error(
        err.message === "NETWORK_ERROR" ? t("errors.network") : err.message || t("errors.generic"),
      );
    }
  };

  const startBidding = async () => {
    try {
      await api.post(`/tenders/${tenderId}/bidding`, {});
      toast.success(t("tenders.biddingStarted", { defaultValue: "Bidding started." }));
    } catch (err) {
      toast.error(
        err.message === "NETWORK_ERROR" ? t("errors.network") : err.message || t("errors.generic"),
      );
    }
  };

  return (
    <div className="space-y-5">
      <div className="flex items-center gap-2 text-xs muted">
        <Link to="/app/tenders" className="hover:text-teal-700">
          {t("tenders.detail.breadcrumb")}
        </Link>
        <span>/</span>
        <span className="truncate">{tenderReference(tender) || tenderTitle(tender)}</span>
      </div>

      <Card>
        <CardContent className="space-y-5">
          <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
            <div className="flex min-w-0 items-start gap-4">
              <span className="flex h-12 w-12 shrink-0 items-center justify-center rounded-xl bg-teal-50 text-teal-700 dark:bg-teal-950 dark:text-teal-300">
                <FileText className="h-6 w-6" />
              </span>
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <h1 className="text-xl font-semibold tracking-tight text-navy-900 dark:text-white sm:text-2xl">
                    {tenderTitle(tender)}
                  </h1>
                  <StatusBadge
                    status={tenderStatus(tender)}
                    label={t(`tenders.statuses.${tenderStatus(tender)}`, {
                      defaultValue: tenderStatus(tender),
                    })}
                  />
                  {matchedTerms(tender).length ? (
                    <Badge tone="teal">{matchedTerms(tender).slice(0, 3).join(" · ")}</Badge>
                  ) : null}
                </div>
                <p className="mt-1 text-sm muted">
                  {[tender.authority, tenderReference(tender)].filter(Boolean).join(" · ") || "—"}
                </p>
              </div>
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-2">
              <Button variant="outline" size="sm" onClick={startBidding}>
                <ShieldCheck className="h-3.5 w-3.5" />
                {t("tenders.startBidding", { defaultValue: "Start bidding" })}
              </Button>
              <Button variant="outline" size="sm" onClick={downloadCalendar}>
                <CalendarPlus className="h-3.5 w-3.5" />
                {t("common.exportCalendar")}
              </Button>
              {tender.source_url ? (
                <a
                  href={tender.source_url}
                  target="_blank"
                  rel="noreferrer noopener"
                  className="inline-flex shrink-0 items-center gap-2 rounded-xl border border-navy-200 px-3.5 py-2 text-xs font-semibold text-navy-700 hover:bg-navy-50 dark:border-navy-700 dark:text-navy-200 dark:hover:bg-navy-800"
                >
                  {t("tenders.source")}
                  <ExternalLink className="h-3.5 w-3.5" />
                </a>
              ) : null}
            </div>
          </div>

          <div className="grid gap-4 border-t border-navy-100 pt-4 dark:border-navy-800 sm:grid-cols-3">
            <div>
              <p className="text-[10px] font-bold uppercase tracking-wide text-navy-400">{t("tenders.authority")}</p>
              <p className="mt-1 text-sm font-medium text-navy-900 dark:text-white">{tender.authority || "—"}</p>
            </div>
            <div>
              <p className="text-[10px] font-bold uppercase tracking-wide text-navy-400">{t("tenders.reference")}</p>
              <p className="mt-1 text-sm font-medium text-navy-900 dark:text-white">
                {tenderReference(tender) || "—"}
              </p>
            </div>
            <div>
              <p className="text-[10px] font-bold uppercase tracking-wide text-navy-400">{t("tenders.deadline")}</p>
              <p className="mt-1 inline-flex items-center gap-1.5 text-sm font-medium text-navy-900 dark:text-white">
                <CalendarClock className="h-3.5 w-3.5 text-navy-400" />
                {tenderDeadline(tender) ? formatDate(tenderDeadline(tender), currentLocale()) : "—"}
              </p>
            </div>
          </div>
        </CardContent>
      </Card>

      {tender.similarity ? (
        <SimilarityEvidence similarity={tender.similarity} />
      ) : null}

      <div
        role="tablist"
        aria-label={t("tenders.detail.sections")}
        className="flex flex-wrap gap-1 rounded-xl border border-navy-100 bg-white p-1 dark:border-navy-800 dark:bg-navy-900"
      >
        {TABS.map((tab) => (
          <button
            key={tab}
            type="button"
            role="tab"
            aria-selected={activeTab === tab}
            onClick={() => openTab(tab)}
            className={
              activeTab === tab
                ? "shrink-0 rounded-lg bg-teal-50 px-3.5 py-2 text-xs font-semibold text-teal-800 dark:bg-teal-950 dark:text-teal-200"
                : "shrink-0 rounded-lg px-3.5 py-2 text-xs font-medium text-navy-500 hover:bg-navy-50 hover:text-navy-800 dark:hover:bg-navy-800 dark:hover:text-white"
            }
          >
            {t(`tenders.detail.${tab}`)}
          </button>
        ))}
      </div>

      {activeTab === "overview" ? (
        <TenderOverviewPanel tender={tender} tenderId={tenderId} onOpenTab={openTab} />
      ) : activeTab === "documents" ? (
        <TenderDocumentsPanel
          tenderId={tenderId}
          onExtracted={() => setRequirementsKey((value) => value + 1)}
        />
      ) : activeTab === "requirements" ? (
        <TenderRequirementsPanel tenderId={tenderId} refreshKey={requirementsKey} />
      ) : activeTab === "score" ? (
        <TenderScorePanel tenderId={tenderId} onOpenTab={openTab} />
      ) : activeTab === "eligibility" ? (
        <TenderEligibilityPanel tenderId={tenderId} onOpenTab={openTab} />
      ) : activeTab === "compliance" ? (
        <TenderTasksPanel tenderId={tenderId} complianceOnly phase="pre_award" />
      ) : activeTab === "legal" ? (
        <TenderLegalPanel tenderId={tenderId} />
      ) : activeTab === "changes" ? (
        <TenderChangesPanel tenderId={tenderId} />
      ) : activeTab === "tasks" ? (
        <TenderTasksPanel tenderId={tenderId} phase="pre_award" />
      ) : activeTab === "obligations" ? (
        <TenderTasksPanel tenderId={tenderId} phase="post_award" />
      ) : (
        <Card>
          <CardContent className="py-10">
            <EmptyState
              icon={FileText}
              title={t("tenders.detail.unavailableTitle")}
              description={t("tenders.detail.unavailableBody")}
            />
          </CardContent>
        </Card>
      )}
    </div>
  );
}
