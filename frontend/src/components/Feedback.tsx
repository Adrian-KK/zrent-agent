import { flowLabel } from "../flowLabels";
import { getLocale, text, useLocale } from "../i18n";
// Shared user-facing feedback: plain-language errors (internal codes folded into details) and wallet deadlines.
import { useEffect, useState } from "react";
import { ApiError } from "../api/requests";
import { PAYMENTS_DISABLED_DETAIL } from "../api/payments";
import stage from "./StageTwo.module.css";
import workspace from "./Workspace.module.css";

export interface Notice {
  message: string;
  code?: string;
}

// Plain-language reason + next step for internal error codes returned by the API.
const CODE_TEXT: Record<string, string> = {
  payments_disabled: PAYMENTS_DISABLED_DETAIL,
  residence_required: "需要先取得有效的居住凭证才能办理这一项。请先完成入住确认与凭证签发。",
  registry_unavailable: "暂时无法核验测试网登记状态。请稍后在此页面重试。",
  income_precheck_required: "付款前需要先通过这套房源的收入预检。",
  lease_not_active: "这份租约尚未生效或已经失效，暂时不能付款。",
  not_found_or_not_owned: "没有找到对应的记录，或这条记录不属于当前账户。",
  lease_id_required: "这套房源有多份有效租约，系统无法自动确定付款对应哪一份，请联系物业处理。",
  payment_already_exists: "这套房源本月已经有一笔待处理或已确认的付款，请在办理进度中查看。",
  invalid_input: "提交的内容不符合要求，请检查后重试。",
  stale_version: "内容已经更新过，请刷新后按最新版本继续。",
  rate_limited: "操作太频繁了，请稍后再试。",
  wrong_action: "这条申请不是当前页面能办理的类型。",
};

export function toNotice(err: unknown, fallback = "暂时无法连接服务，请稍后重试。"): Notice {
  if (err instanceof ApiError) return { message: CODE_TEXT[err.code] ?? err.message, code: err.code };
  return { message: fallback };
}

export function formatNotice(notice: Notice): string {
  const message = flowLabel(notice.message);
  if (getLocale() === "zh" || !/[\u3400-\u9fff]/.test(message)) return message;
  if (notice.code && CODE_TEXT[notice.code]) return flowLabel(CODE_TEXT[notice.code]);
  return "The service could not complete this request. Please check the details and try again.";
}

// Main text stays readable; the raw code is only available on demand for support/debugging.
export function NoticeDetail({ code }: { code?: string }) {
  useLocale();
  if (!code) return null;
  return (
    <details style={{ marginTop: 4, fontSize: ".75rem", color: "var(--muted)" }}>
      <summary style={{ cursor: "pointer" }}>{flowLabel("技术详情")}</summary>
      <code>{code}</code>
    </details>
  );
}

// Grey placeholder with the footprint of the real card while it loads ("card" = 收入预检卡,
// "residency" = 入住凭证卡). Screen readers get the plain label.
export function LoadingCard({ label, variant = "card" }: { label: string; variant?: "card" | "residency" }) {
  useLocale();
  return (
    <div className={workspace.skeletonCard} data-variant={variant} role="status" aria-busy="true">
      <span className={workspace.srOnly}>{flowLabel(label)}</span>
      <i aria-hidden="true" /><i aria-hidden="true" /><i aria-hidden="true" /><i aria-hidden="true" /><i aria-hidden="true" />
    </div>
  );
}

// Unified load-error banner: plain message first; the raw code / service address only under 技术详情.
export function LoadFailed({ notice, detail, variant = "card" }: { notice: Notice; detail?: string; variant?: "card" | "residency" }) {
  useLocale();
  const technical = [notice.code, detail?.replace(/^无法连接/, flowLabel("无法连接"))].filter(Boolean).join(" · ");
  return (
    <div className={`${stage.bannerError} ${workspace.loadFailed}`} data-variant={variant} role="alert">
      <strong>{flowLabel("加载失败")}</strong>
      <span>{formatNotice(notice)}</span>
      {technical && (
        <details style={{ marginTop: 4, fontSize: ".75rem" }}>
          <summary style={{ cursor: "pointer" }}>{flowLabel("技术详情")}</summary>
          <code>{technical}</code>
        </details>
      )}
    </div>
  );
}

const zoneName = (() => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "本地时区";
  } catch {
    return "本地时区";
  }
})();

function remaining(ms: number): string {
  if (ms <= 0) return flowLabel("已到期");
  const total = Math.ceil(ms / 1000);
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  if (minutes >= 60) return text(`${Math.floor(minutes / 60)}h ${minutes % 60}m remaining`, `剩余 ${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`);
  const time = `${minutes}:${String(seconds).padStart(2, "0")}`;
  return text(`${time} remaining`, `剩余 ${time}`);
}

// Wallet deadline with the viewer's time zone plus a live countdown.
export function Deadline({ iso }: { iso: string }) {
  const { locale } = useLocale();
  const target = new Date(iso).getTime();
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (target <= Date.now()) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [target]);
  if (Number.isNaN(target)) return null;
  const clock = new Date(target).toLocaleTimeString(locale, { hour12: false, timeZoneName: "short" });
  return (
    <span>
      <time dateTime={iso} title={flowLabel(zoneName)}>{clock} ({flowLabel(zoneName)})</time> · {remaining(target - now)}
    </span>
  );
}
