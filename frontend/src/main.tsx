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

const services = [
  { id: "precheck", label: "收入预检", legacyPath: /^\/(?:c03|verify)(?:\/|$)/, Page: C03Page },
  { id: "payment", label: "租金付款", legacyPath: /^\/payment(?:\/|$)/, Page: PaymentPage },
  { id: "residency", label: "入住凭证", legacyPath: /^\/b02(?:\/|$)/, Page: B02Page },
  { id: "parking", label: "居民停车", legacyPath: /^\/parking(?:\/|$)/, Page: ParkingPage },
  { id: "reviews", label: "匿名评价", legacyPath: /^\/reviews(?:\/|$)/, Page: ReviewsPage },
];

function locationKey() {
  return window.location.pathname + window.location.search;
}

function isThreadDetail(pathname: string, search: string) {
  return /^\/verify\/[A-Za-z0-9_-]+\/?$/.test(pathname) &&
    new URLSearchParams(search).get("flow") === "agent";
}

function App() {
  const [route, setRoute] = useState(locationKey);
  const [requestRevision, setRequestRevision] = useState(0);
  const [pathname, query] = route.split("?");
  const view = new URLSearchParams(query).get("view");
  const service = services.find((item) => pathname === "/status" ? item.id === view : item.legacyPath.test(pathname));
  const Page = service?.Page;
  const threadDetail = isThreadDetail(pathname, query ?? "");
  const showStatus = !threadDetail && (pathname === "/status" || !!Page);
  const previousRoute = useRef(route);
  const openFrom = useRef<HTMLAnchorElement | null>(null);
  const main = useRef<HTMLElement>(null);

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
      showStatus ? "[data-status-heading]" : "[data-workspace-heading]";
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
    const transition = view?.animate([{ opacity: 0.5 }, { opacity: 1 }], {
      duration: 180,
      easing: "cubic-bezier(.2, .75, .2, 1)",
    });
    return () => transition?.cancel();
  }, [pathname, route, showStatus, threadDetail]);

  useEffect(() => {
    document.title = "ZRent · " + (showStatus ? "办理情况" : "租务助理");
  }, [showStatus]);

  const detail = threadDetail ? (
    <section className={styles.detail} key={route} aria-label="收入预检确认卡">
      <header className={styles.asideHeader}>
        <h2 tabIndex={-1} data-detail-heading>确认卡</h2>
        <a href="/" className={styles.textAction}>返回对话</a>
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
      <div className={styles.layout}>
        <aside className={styles.sidebar}>
          <nav className={styles.sidebarNav} aria-label="租务导航" data-status={showStatus}>
            <a href="/" aria-current={!showStatus ? "page" : undefined}>对话</a>
            <a href="/status" aria-current={showStatus ? "page" : undefined}>办理情况</a>
            {/* The shared capsule follows the pointed or focused link, inspired by LeiBox Fluid Tooltip. */}
            <span className={styles.sidebarHint} aria-hidden="true">
              <span>继续租务对话</span>
              <span>查看申请与租住进展</span>
            </span>
          </nav>
        </aside>
        <main ref={main} className={styles.main}>
          <AgentPage active={!showStatus} detail={detail} requestRevision={requestRevision} />
          {showStatus && <StatusPage detail={statusDetail} />}
        </main>
      </div>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<React.StrictMode><App /></React.StrictMode>);
