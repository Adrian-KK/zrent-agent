import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { AgentPage } from "./pages/AgentPage";
import { B02Page } from "./pages/B02Page";
import { C03Page } from "./pages/C03Page";
import { ParkingPage } from "./pages/ParkingPage";
import { PaymentPage } from "./pages/PaymentPage";
import { ReviewsPage } from "./pages/ReviewsPage";
import { StatusPage } from "./pages/StatusPage";
import styles from "./components/Workspace.module.css";
import "./global.css";

// /c03 and /b02 are kept as legacy aliases; /precheck and /residency are the self-explanatory names.
const services = [
  { id: "precheck", label: "收入预检", legacyPath: /^\/(?:precheck|c03|verify)(?:\/|$)/, Page: C03Page },
  { id: "payment", label: "付款", legacyPath: /^\/payment(?:\/|$)/, Page: PaymentPage },
  { id: "residency", label: "入住凭证", legacyPath: /^\/(?:residency|b02)(?:\/|$)/, Page: B02Page },
  { id: "parking", label: "停车", legacyPath: /^\/parking(?:\/|$)/, Page: ParkingPage },
  { id: "reviews", label: "评价", legacyPath: /^\/reviews(?:\/|$)/, Page: ReviewsPage },
];

function NotFound() {
  return (
    <section className={styles.workspace} aria-label="页面不存在">
      <header className={styles.workspaceHeader}>
        <h1 data-status-heading tabIndex={-1}>页面不存在</h1>
      </header>
      <div className={styles.welcome}>
        <p>你访问的地址 <code>{window.location.pathname}</code> 不存在，可能是链接写错了或页面已经调整。</p>
        <p><a href="/" className={styles.textAction}>回到首页 →</a>{"　"}<a href="/status" className={styles.textAction}>查看办理进度 →</a></p>
      </div>
    </section>
  );
}

function locationKey() {
  return window.location.pathname + window.location.search;
}

function isThreadDetail(pathname: string, search: string) {
  return /^\/verify\/[A-Za-z0-9_-]+\/?$/.test(pathname) &&
    new URLSearchParams(search).get("flow") === "agent";
}

function App() {
  const [route, setRoute] = useState(locationKey);
  const [historyHost, setHistoryHost] = useState<HTMLElement | null>(null);
  const [historyPreference, setHistoryPreference] = useState<boolean>();
  const [narrow, setNarrow] = useState(() => window.matchMedia("(max-width: 760px)").matches);
  const historyOpen = historyPreference ?? !narrow;
  const [requestRevision, setRequestRevision] = useState(0);
  const [pathname, query] = route.split("?");
  const view = new URLSearchParams(query).get("view");
  const service = services.find((item) => pathname === "/status" ? item.id === view : item.legacyPath.test(pathname));
  const Page = service?.Page;
  const threadDetail = isThreadDetail(pathname, query ?? "");
  const showStatus = !threadDetail && (pathname === "/status" || !!Page);
  const notFound = !threadDetail && !showStatus && pathname !== "/";
  const pageTitle = notFound ? "页面不存在" : showStatus ? (service?.label ?? "办理进度") : "租务助理";
  const previousRoute = useRef(route);
  const openFrom = useRef<HTMLAnchorElement | null>(null);
  const main = useRef<HTMLElement>(null);

  useEffect(() => {
    const media = window.matchMedia("(max-width: 760px)");
    const update = () => {
      setNarrow(media.matches);
      setHistoryPreference(undefined);
    };
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);

  function openChat() {
    if (locationKey() !== "/") {
      history.pushState(null, "", "/");
      setRoute("/");
    }
    if (narrow) setHistoryPreference(false);
  }

  useEffect(() => {
    function sync() { setRoute(locationKey()); }
    function onLink(event: MouseEvent) {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
      const link = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>("a[href]") : null;
      if (!link || link.target || link.hasAttribute("download")) return;
      const url = new URL(link.href);
      if (url.origin !== location.origin || url.hash) return;
      if (url.pathname !== "/" && url.pathname !== "/status" && !services.some((item) => item.legacyPath.test(url.pathname))) return;
      event.preventDefault();
      const next = url.pathname + url.search;
      if (next === locationKey()) return;
      if (link.hasAttribute("data-thread-request") && isThreadDetail(url.pathname, url.search)) openFrom.current = link;
      history.pushState(null, "", next);
      setRoute(next);
    }
    window.addEventListener("popstate", sync);
    document.addEventListener("click", onLink);
    return () => {
      window.removeEventListener("popstate", sync);
      document.removeEventListener("click", onLink);
    };
  }, []);

  useLayoutEffect(() => {
    if (previousRoute.current === route) return;
    const [previousPath, previousQuery] = previousRoute.current.split("?");
    previousRoute.current = route;
    const selector = threadDetail ? "[data-detail-heading]" :
      showStatus || notFound ? "[data-status-heading]" : "[data-workspace-heading]";
    const heading = main.current?.querySelector<HTMLElement>(selector);
    if (main.current && (previousPath !== pathname || showStatus)) main.current.scrollTop = 0;
    if (pathname === "/" && isThreadDetail(previousPath, previousQuery ?? "")) {
      const trigger = openFrom.current;
      openFrom.current = null;
      if (trigger?.isConnected && trigger.getClientRects().length) {
        trigger.scrollIntoView({ block: "nearest" });
        trigger.focus({ preventScroll: true });
        return;
      }
    }
    heading?.focus({ preventScroll: true });
    if (threadDetail || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const view = heading?.closest<HTMLElement>("." + styles.workspace);
    const transition = view?.animate([{ opacity: 0.62, transform: "translateY(5px)" }, { opacity: 1, transform: "translateY(0)" }], {
      duration: 180,
      easing: "cubic-bezier(.2, .75, .2, 1)",
    });
    return () => transition?.cancel();
  }, [pathname, route, showStatus, threadDetail, notFound]);

  // The tab title is owned here only (sub-pages no longer set it), and is re-applied on every route
  // change so switching between aliases such as /residency → /b02 never leaves a stale title.
  useEffect(() => {
    document.title = "ZRent · " + pageTitle;
  }, [pageTitle, route]);

  const detail = threadDetail ? (
    <section className={styles.detail} key={route} aria-label="收入预检确认卡">
      <header className={styles.asideHeader}>
        <h2 tabIndex={-1} data-detail-heading>确认卡</h2>
        <span className={styles.detailActions}>
          {/* One group: 44px round icon buttons, each with a visible caption (no hover-only tooltip). */}
          {!historyOpen && (
            <button type="button" className={styles.iconAction} aria-controls="workspace-history"
              onClick={() => setHistoryPreference(true)}>
              <span className={styles.iconCircle} aria-hidden="true">
                <svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8.5" /><path d="M12 7.5V12l3 2" /></svg>
              </span>
              <small>历史</small>
            </button>
          )}
          {/* Closing only hides the card; the request itself is untouched. */}
          <a href="/" className={styles.iconAction} aria-label="关闭确认卡（不会取消申请）">
            <span className={styles.iconCircle} aria-hidden="true">
              <svg viewBox="0 0 24 24"><path d="M7 7l10 10M17 7L7 17" /></svg>
            </span>
            <small aria-hidden="true">关闭</small>
          </a>
        </span>
      </header>
      <C03Page embedded onRequestChange={() => setRequestRevision((revision) => revision + 1)} />
    </section>
  ) : undefined;

  const statusDetail = showStatus && Page && service ? (
    <section key={route} className={styles.statusDetail} aria-label={service.label}>
      <Page />
    </section>
  ) : undefined;

  return (
    <div className={styles.app}>
      <header className={styles.masthead}>
        <div className={styles.mastheadInner}>
          <a href="/" className={styles.brand} aria-label="ZRent 租务助理">ZRent</a>
          <span className={styles.network}>Concordium 测试网</span>
        </div>
      </header>
      <div className={styles.layout} data-history-open={historyOpen}>
        <aside className={styles.sidebar}>
          <nav className={styles.sidebarNav} aria-label="租务导航" data-status={showStatus}>
            <a href="/" aria-current={!showStatus && !notFound ? "page" : undefined}>
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 11.5a7.5 7.5 0 0 1-7.5 7.5H5l1.5-3.5A7.5 7.5 0 1 1 20 11.5Z"/><path d="M9 10h6m-6 4h4"/></svg>
              对话
            </a>
            <a href="/status" aria-current={showStatus ? "page" : undefined}>
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5H6a1 1 0 0 0-1 1v14h14V6a1 1 0 0 0-1-1h-2M9 3h6v4H9z"/><path d="m9 13 2 2 4-4"/></svg>
              办理进度
            </a>
            {/* The shared capsule follows the pointed or focused link, inspired by LeiBox Fluid Tooltip. */}
            <span className={styles.sidebarHint} aria-hidden="true">
              <span>继续租务对话</span>
              <span>查看申请与租住进展</span>
            </span>
          </nav>
          <button type="button" className={styles.historyToggle} aria-expanded={historyOpen}
            aria-controls="workspace-history" onClick={() => setHistoryPreference(!historyOpen)}>
            <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="5" width="16" height="14" rx="2"/><path d="M10 5v14"/></svg>
            历史
          </button>
        </aside>
        <aside className={styles.historyPanel} id="workspace-history" aria-label="对话侧栏"
          hidden={!historyOpen} ref={setHistoryHost} />
        <main ref={main} className={styles.main}>
          <AgentPage active={!showStatus && !notFound} detail={detail} requestRevision={requestRevision}
            historyHost={historyHost} onOpenChat={openChat} />
          {showStatus && <StatusPage detail={statusDetail} title={pageTitle} view={statusDetail ? service?.id : undefined} />}
          {notFound && <NotFound />}
        </main>
      </div>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<React.StrictMode><App /></React.StrictMode>);
