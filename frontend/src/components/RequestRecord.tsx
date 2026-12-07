import { type RunCard } from "../api/conversations";
import { type RequestSummary } from "../api/requests";
import styles from "./Workspace.module.css";

const actions: Record<string, string> = {
  income_precheck: "收入预检", parking_general: "居民停车", resident_review: "匿名评价",
  facility_booking: "设施预约", facility_cancel: "取消设施预约", facility_reschedule: "改期",
};

const statuses: Record<string, string> = {
  awaiting_confirmation: "待你确认", awaiting_proof: "等待钱包", awaiting_wallet: "等待钱包",
  awaiting_property: "等待物业", completed: "已完成", confirmed: "已确认",
  cancelled: "已取消", failed: "办理失败", expired: "已过期", service_error: "服务暂不可用",
  verifying: "正在核验", proof_not_obtained: "未取得合格证明", verification_failed: "证明未通过",
  verified: "证明已通过", user_cancelled: "钱包操作已取消",
};

const displayDate = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" });

export function recordTime(iso: string) {
  return displayDate.format(new Date(iso));
}

function requestLink(action: string, requestId: string, thread: boolean): string | undefined {
  const id = encodeURIComponent(requestId);
  if (action === "income_precheck") {
    return thread ? "/verify/" + id + "?flow=agent" : "/status?view=precheck&requestId=" + id;
  }
  if (action === "parking_general") return "/status?view=parking&requestId=" + id;
  if (action === "resident_review") return "/status?view=reviews&requestId=" + id;
}

export function statusLabel(item: Pick<RunCard, "businessStatus" | "proofStatus">): string {
  if (["proof_not_obtained", "verification_failed", "user_cancelled", "service_error"].includes(item.proofStatus)) {
    return statuses[item.proofStatus];
  }
  return statuses[item.businessStatus] ?? item.businessStatus;
}

export function RequestRecord({ item, status, thread = false }: {
  item: RunCard | RequestSummary;
  status?: string;
  thread?: boolean;
}) {
  const href = requestLink(item.action, item.requestId, thread);
  const title = actions[item.action] ?? "租务申请";
  const body = (
    <span className={styles.requestBody}>
      <span className={styles.requestTitle}>{title}</span>
      <span className={styles.requestStatus}>{status ?? statusLabel(item)}</span>
      {"summary" in item && item.summary && <span className={styles.requestSummary}>{item.summary}</span>}
      {!thread && "updatedAt" in item && <time dateTime={item.updatedAt} className={styles.requestSummary}>{recordTime(item.updatedAt)}</time>}
    </span>
  );
  if (!href) return <div className={styles.request}>{body}</div>;
  const selected = window.location.pathname + window.location.search === href;
  return (
    <a href={href} className={styles.request} data-thread-request={thread || undefined} aria-current={selected ? "true" : undefined}>
      {body}
      <span className={styles.requestAction}>{thread && item.action === "income_precheck" ? "打开确认卡" : "查看情况"}</span>
    </a>
  );
}
