import {
  Component,
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import {
  ChevronUp,
  Database,
  Film,
  Maximize2,
  RefreshCw,
} from "lucide-react";
import gsap from "gsap";
import "./DirectorShell.css";
import { ApdApiClient, ApdApiError } from "./shared/api";
import { getMockLabSnapshot, type DesignLabSnapshot } from "./shared/mockData";
import type {
  DataSourceMode,
  DeploymentVersionRef,
  DesignVariantId,
  ModelPurpose,
  ScenarioPreset,
  VariantActionHandlers,
  VariantProps,
  WorkbenchViewId,
} from "./shared/types";

const VariantA = lazy(() => import("./variant-a"));
const VariantB = lazy(() => import("./variant-b"));
const VariantC = lazy(() => import("./variant-c"));

const VARIANT_OPTIONS: ReadonlyArray<{ id: DesignVariantId; label: string }> = [
  { id: "variant-a", label: "方案 A" },
  { id: "variant-b", label: "方案 B" },
  { id: "variant-c", label: "方案 C" },
];

const PRESET_OPTIONS: ReadonlyArray<{
  id: ScenarioPreset;
  label: string;
  tone?: "alert" | "warn";
}> = [
  { id: "normal", label: "normal" },
  { id: "red-alert", label: "red-alert", tone: "alert" },
  { id: "conflict-412", label: "conflict-412", tone: "warn" },
];

const SOURCE_OPTIONS: ReadonlyArray<{
  id: DataSourceMode;
  label: string;
  tone?: "live";
}> = [
  { id: "mock", label: "mock" },
  { id: "live", label: "live", tone: "live" },
];

class VariantSlotBoundary extends Component<
  { variantId: DesignVariantId; children: ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  render() {
    if (this.state.error) {
      return (
        <div style={{ padding: "80px 24px", fontFamily: "system-ui, sans-serif" }}>
          <h2>方案槽位渲染异常 ({this.props.variantId})</h2>
          <pre style={{ fontSize: 12, color: "#b91c1c" }}>
            {this.state.error.message}
          </pre>
        </div>
      );
    }
    return this.props.children;
  }
}

function readInitialSearchParam<T extends string>(
  key: string,
  allowed: readonly T[],
  fallback: T,
): T {
  if (typeof window === "undefined") return fallback;
  const val = new URLSearchParams(window.location.search).get(key);
  if (val && (allowed as readonly string[]).includes(val)) {
    return val as T;
  }
  return fallback;
}

export default function DirectorShell() {
  const [variantId, setVariantId] = useState<DesignVariantId>(() =>
    readInitialSearchParam(
      "variant",
      ["variant-a", "variant-b", "variant-c"],
      "variant-a",
    ),
  );
  const [preset, setPreset] = useState<ScenarioPreset>(() =>
    readInitialSearchParam(
      "preset",
      ["normal", "red-alert", "conflict-412"],
      "normal",
    ),
  );
  const [dataSource, setDataSource] = useState<DataSourceMode>(() =>
    readInitialSearchParam("source", ["mock", "live"], "mock"),
  );
  const [activeView, setActiveView] = useState<WorkbenchViewId>(() =>
    readInitialSearchParam(
      "view",
      ["workbench", "templates", "quality"],
      "workbench",
    ),
  );
  const [collapsed, setCollapsed] = useState(false);

  const [snapshot, setSnapshot] = useState<DesignLabSnapshot>(() =>
    getMockLabSnapshot(preset),
  );
  const [isLoading, setIsLoading] = useState(false);
  const [liveFallbackNotice, setLiveFallbackNotice] = useState<string | null>(
    null,
  );

  const apiClient = useMemo(() => new ApdApiClient(dataSource), []);

  // Keep query params synchronized via SPA history API (no reload)
  useEffect(() => {
    const url = new URL(window.location.href);
    url.searchParams.set("variant", variantId);
    url.searchParams.set("preset", preset);
    url.searchParams.set("source", dataSource);
    url.searchParams.set("view", activeView);
    window.history.replaceState(null, "", url.pathname + url.search);
  }, [variantId, preset, dataSource, activeView]);

  const loadSnapshot = useCallback(async () => {
    apiClient.setMode(dataSource);
    setIsLoading(true);
    try {
      const result = await apiClient.loadDesignLabSnapshot(preset);
      setSnapshot(result.snapshot);
      setLiveFallbackNotice(result.notice);
    } finally {
      setIsLoading(false);
    }
  }, [apiClient, dataSource, preset]);

  useEffect(() => {
    void loadSnapshot();
  }, [loadSnapshot]);

  // Ensure any GSAP timelines created by the previous variant are cleared on unmount
  useEffect(() => {
    return () => {
      gsap.globalTimeline.clear();
    };
  }, [variantId]);

  const actions = useMemo<VariantActionHandlers>(
    () => ({
      onApplyDefaults: async (taskId: string) => {
        if (dataSource === "live") {
          try {
            await apiClient.applyDefaults(taskId);
            await loadSnapshot();
            return;
          } catch (err) {
            if (err instanceof ApdApiError) {
              setLiveFallbackNotice(`Live 套用默认失败 (${err.code})，已在本地演示态执行`);
            }
          }
        }
        setSnapshot((prev) => {
          const nextFields = prev.workbench.fields.map((field) => {
            if (
              field.is_default_applicable &&
              field.value_source_tier === "ABSTAIN_NULL" &&
              field.default_candidate_value !== null
            ) {
              return {
                ...field,
                output_value: field.default_candidate_value,
                value_source_tier: "TEMPLATE_DEFAULT" as const,
                confidence_score: 0.0,
                render_status: "VERIFIED" as const,
                reason: "已通过显式确认一键套用模板合规基线默认值",
                pending_action: null,
              };
            }
            return field;
          });
          return {
            ...prev,
            workbench: {
              ...prev.workbench,
              task: {
                ...prev.workbench.task,
                source_task_id: prev.workbench.task.task_id,
                task_id: `${prev.workbench.task.task_id}-defaults`,
                defaults_applied: true,
              },
              fields: nextFields,
              summary: {
                ...prev.workbench.summary,
                filled_count: nextFields.filter((f) => f.output_value !== null).length,
                abstained_count: nextFields.filter(
                  (f) => f.value_source_tier === "ABSTAIN_NULL",
                ).length,
                defaults_applied_count: nextFields.filter(
                  (f) => f.value_source_tier === "TEMPLATE_DEFAULT",
                ).length,
              },
            },
          };
        });
      },

      onSignOffRedAlert: async (fieldId: string, note: string) => {
        setSnapshot((prev) => ({
          ...prev,
          workbench: {
            ...prev.workbench,
            fields: prev.workbench.fields.map((field) =>
              field.field_id === fieldId && field.red_alert_signoff
                ? {
                    ...field,
                    red_alert_signoff: {
                      ...field.red_alert_signoff,
                      status: "SIGNED_OFF",
                      signed_by: prev.currentUser.subject,
                      signed_at: new Date().toISOString(),
                      note: note || "已核验原件并签发红警放行",
                    },
                  }
                : field,
            ),
          },
        }));
      },

      onSubmitCorrection: async ({
        fieldPath,
        profileFieldId,
        newValue,
        reason,
        ifMatch,
      }) => {
        if (
          preset === "conflict-412" &&
          ifMatch !== snapshot.workbench.conflict412.current_server_etag
        ) {
          return {
            ok: false,
            errorCode: "REQ_VERSION_CONFLICT",
            message: snapshot.workbench.conflict412.message,
          };
        }

        if (dataSource === "live") {
          try {
            const target = snapshot.workbench.fields.find(
              (f) => f.field_path === fieldPath,
            );
            await apiClient.submitCorrection({
              companyId: snapshot.workbench.company.company_id,
              baseProfileVersionId: snapshot.workbench.profile.profile_version_id,
              fieldPath,
              profileFieldId,
              newValue,
              reason,
              ifMatch,
              evidence: target?.evidence ?? [],
            });
            await loadSnapshot();
            return { ok: true };
          } catch (err) {
            if (err instanceof ApdApiError) {
              return {
                ok: false,
                errorCode: err.code as VariantProps["workbench"]["conflict412"]["error_code"],
                message: err.message,
              };
            }
          }
        }

        setSnapshot((prev) => ({
          ...prev,
          workbench: {
            ...prev.workbench,
            profile: {
              ...prev.workbench.profile,
              version_no: prev.workbench.profile.version_no + 1,
              revision: prev.workbench.profile.revision + 1,
              etag: `W/"profile-v${prev.workbench.profile.version_no + 1}-r${prev.workbench.profile.revision + 1}"`,
            },
            fields: prev.workbench.fields.map((f) =>
              f.field_path === fieldPath
                ? {
                    ...f,
                    output_value: newValue,
                    confirmation_status: "HUMAN_CONFIRMED",
                    alert_level: "GREEN",
                    reason: `人工复核纠错 (${reason})`,
                    pending_action: null,
                  }
                : f,
            ),
            conflict412: {
              ...prev.workbench.conflict412,
              active: false,
            },
          },
        }));
        return { ok: true };
      },

      onToggleTemplateDefaultRule: async (templateFieldId, enabled) => {
        setSnapshot((prev) => ({
          ...prev,
          templatesState: {
            ...prev.templatesState,
            fields: prev.templatesState.fields.map((tf) =>
              tf.template_field_id === templateFieldId && tf.default_rule
                ? {
                    ...tf,
                    default_rule: { ...tf.default_rule, enabled },
                  }
                : tf,
            ),
          },
        }));
      },

      onPublishTemplate: async (templateId, ifMatch) => {
        if (dataSource === "live") {
          try {
            await apiClient.publishTemplate(templateId, ifMatch);
            await loadSnapshot();
            return;
          } catch {
            // Fall through to local update notice
          }
        }
        setSnapshot((prev) => ({
          ...prev,
          templatesState: {
            ...prev.templatesState,
            templates: prev.templatesState.templates.map((t) =>
              t.template_id === templateId ? { ...t, status: "PUBLISHED" } : t,
            ),
            selected_template:
              prev.templatesState.selected_template.template_id === templateId
                ? { ...prev.templatesState.selected_template, status: "PUBLISHED" }
                : prev.templatesState.selected_template,
          },
        }));
      },

      onApproveCutover: async ({
        offlineReportTaskId,
        candidateVersion,
        reason,
      }: {
        offlineReportTaskId: string;
        candidateVersion: DeploymentVersionRef;
        reason: string;
      }) => {
        if (!snapshot.qualityState.guardrail.can_approve_cutover) {
          return {
            ok: false,
            errorCode: "REQ_PRECONDITION",
            message: snapshot.qualityState.guardrail.blocking_reasons.join("; "),
          };
        }
        if (dataSource === "live") {
          try {
            await apiClient.approveCutover({
              offlineReportTaskId,
              candidateVersion,
              reason,
            });
            await loadSnapshot();
            return { ok: true };
          } catch (err) {
            if (err instanceof ApdApiError) {
              return { ok: false, message: err.message };
            }
          }
        }
        setSnapshot((prev) => ({
          ...prev,
          qualityState: {
            ...prev.qualityState,
            cutover_state: {
              ...prev.qualityState.cutover_state,
              active_versions: {
                ...prev.qualityState.cutover_state.active_versions,
                [candidateVersion.purpose]: candidateVersion,
              },
            },
          },
        }));
        return { ok: true };
      },

      onRollbackVersion: async ({
        purpose,
        targetVersionId,
        reason,
      }: {
        purpose: ModelPurpose;
        targetVersionId: string;
        reason: string;
      }) => {
        if (!snapshot.qualityState.guardrail.can_rollback) {
          return {
            ok: false,
            errorCode: "REQ_VERSION_CONFLICT",
            message: snapshot.qualityState.guardrail.blocking_reasons.join("; "),
          };
        }
        if (dataSource === "live") {
          try {
            await apiClient.rollbackCutover({ purpose, targetVersionId, reason });
            await loadSnapshot();
            return { ok: true };
          } catch (err) {
            if (err instanceof ApdApiError) {
              return { ok: false, message: err.message };
            }
          }
        }
        setSnapshot((prev) => {
          const candidates =
            prev.qualityState.cutover_state.approved_versions[purpose] ?? [];
          const restored = candidates.find(
            (v) => v.version_id === targetVersionId,
          );
          if (!restored) return prev;
          return {
            ...prev,
            qualityState: {
              ...prev.qualityState,
              cutover_state: {
                ...prev.qualityState.cutover_state,
                active_versions: {
                  ...prev.qualityState.cutover_state.active_versions,
                  [purpose]: restored,
                },
              },
            },
          };
        });
        return { ok: true };
      },

      onRequestDownload: async (taskId, purpose) => {
        if (dataSource === "live") {
          try {
            return await apiClient.requestDownloadTicket(taskId, purpose);
          } catch {
            // Fall through to mock response
          }
        }
        return {
          url: `/api/v1/downloads/ticket-${taskId}?exp=1797310000`,
          expires_at: new Date(Date.now() + 60_000).toISOString(),
          sha256: "8b9c1f2e3d4a5061728394a5b6c7d8e9f0a1b2c3d4e5f60718293a4b5c6d7e8f",
          has_red_alerts: snapshot.workbench.task.has_red_alerts,
        };
      },
    }),
    [apiClient, dataSource, loadSnapshot, preset, snapshot],
  );

  const variantProps: VariantProps = {
    variantId,
    preset,
    dataSource,
    activeView,
    onViewChange: setActiveView,
    currentUser: snapshot.currentUser,
    workbench: snapshot.workbench,
    templatesState: snapshot.templatesState,
    qualityState: snapshot.qualityState,
    actions,
    isLoading,
    liveFallbackNotice,
    onRefreshData: loadSnapshot,
  };

  const renderVariant = () => {
    switch (variantId) {
      case "variant-a":
        return <VariantA {...variantProps} />;
      case "variant-b":
        return <VariantB {...variantProps} />;
      case "variant-c":
        return <VariantC {...variantProps} />;
    }
  };

  return (
    <>
      <aside
        id="director-bar"
        className={collapsed ? "director-collapsed" : undefined}
        aria-label="Design Lab 导演台控制条"
      >
        {collapsed ? (
          <>
            <span className="director-label">
              <Film size={13} />
              {VARIANT_OPTIONS.find((v) => v.id === variantId)?.label} · {preset}
            </span>
            <button
              type="button"
              className="director-icon-btn"
              title="展开导演台"
              aria-label="展开导演台"
              onClick={() => setCollapsed(false)}
            >
              <Maximize2 size={12} />
            </button>
          </>
        ) : (
          <>
            <span className="director-label">
              <Film size={13} />
              导演台
            </span>

            <div className="director-group" role="group" aria-label="方案切换">
              {VARIANT_OPTIONS.map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  className="director-btn"
                  data-active={variantId === opt.id}
                  onClick={() => setVariantId(opt.id)}
                >
                  {opt.label}
                </button>
              ))}
            </div>

            <div className="director-group" role="group" aria-label="场景预设">
              {PRESET_OPTIONS.map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  className="director-btn"
                  data-tone={opt.tone}
                  data-active={preset === opt.id}
                  onClick={() => setPreset(opt.id)}
                >
                  {opt.label}
                </button>
              ))}
            </div>

            <div className="director-group" role="group" aria-label="数据源">
              <span
                style={{
                  display: "inline-flex",
                  alignItems: "center",
                  paddingLeft: 6,
                  paddingRight: 2,
                  color: "#94a3b8",
                }}
              >
                <Database size={12} />
              </span>
              {SOURCE_OPTIONS.map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  className="director-btn"
                  data-tone={opt.tone}
                  data-active={dataSource === opt.id}
                  onClick={() => setDataSource(opt.id)}
                >
                  {opt.label}
                </button>
              ))}
            </div>

            {liveFallbackNotice ? (
              <span className="director-pill-tag" title={liveFallbackNotice}>
                Mock Fallback
              </span>
            ) : null}

            <button
              type="button"
              className="director-icon-btn"
              title="刷新数据"
              aria-label="刷新数据"
              onClick={() => void loadSnapshot()}
            >
              <RefreshCw size={12} />
            </button>

            <button
              type="button"
              className="director-icon-btn"
              title="收起为角落胶囊"
              aria-label="收起导演台"
              onClick={() => setCollapsed(true)}
            >
              <ChevronUp size={13} />
            </button>
          </>
        )}
      </aside>

      {/* Keyed by variantId so switching variants thoroughly unmounts old variant state & styles */}
      <VariantSlotBoundary key={variantId} variantId={variantId}>
        <Suspense
          fallback={
            <div
              style={{
                padding: "88px 24px",
                fontFamily: "system-ui, sans-serif",
                fontSize: 13,
                opacity: 0.7,
              }}
            >
              正在加载 {variantId} ...
            </div>
          }
        >
          {renderVariant()}
        </Suspense>
      </VariantSlotBoundary>
    </>
  );
}
