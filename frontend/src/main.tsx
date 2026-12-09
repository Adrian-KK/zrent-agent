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
import { setLocale, text as t, useLocale } from "./i18n";
import "./global.css";

// /c03 and /b02 are kept as legacy aliases; /precheck and /residency are the self-explanatory names.
function FacilitiesPage() {
  return <C03Page facility />;
}

const services = [
  { id: "facilities", label: () => t("Facility bookings", "设施预约"), legacyPath: /^\/facilities(?:\/|$)/, Page: FacilitiesPage },
  { id: "precheck", label: () => t("Income pre-check", "收入预检"), legacyPath: /^\/(?:precheck|c03|verify)(?:\/|$)/, Page: C03Page },
  { id: "payment", label: () => t("Payment", "付款"), legacyPath: /^\/payment(?:\/|$)/, Page: PaymentPage },
  { id: "residency", label: () => t("Residency", "入住凭证"), legacyPath: /^\/(?:residency|b02)(?:\/|$)/, Page: B02Page },
  { id: "parking", label: () => t("Parking", "停车"), legacyPath: /^\/parking(?:\/|$)/, Page: ParkingPage },
  { id: "reviews", label: () => t("Community reviews", "社区评价"), legacyPath: /^\/reviews(?:\/|$)/, Page: ReviewsPage },
];

function NotFound() {
  return (
    <section className={styles.workspace} aria-label={t("Page not found", "页面不存在")}>
      <header className={styles.workspaceHeader}>
        <h1 data-status-heading tabIndex={-1}>{t("Page not found", "页面不存在")}</h1>
      </header>
      <div className={styles.welcome}>
        <p>{t("No page at", "找不到这个页面")} <code>{window.location.pathname}</code></p>
        <p><a href="/" className={styles.textAction}>{t("Back to chat →", "回到首页 →")}</a>{"　"}<a href="/status" className={styles.textAction}>{t("View progress →", "查看办理进度 →")}</a></p>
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
  const { locale } = useLocale();
  const [route, setRoute] = useState(locationKey);
  const [historyRequested, setHistoryRequested] = useState(false);
  const historyToggle = useRef<HTMLButtonElement>(null);
  const [requestRevision, setRequestRevision] = useState(0);
  const [pathname, query] = route.split("?");
  const view = new URLSearchParams(query).get("view");
  const service = services.find((item) => pathname === "/status" ? item.id === view : item.legacyPath.test(pathname));
  const Page = service?.Page;
  const threadDetail = isThreadDetail(pathname, query ?? "");
  const showStatus = !threadDetail && (pathname === "/status" || !!Page);
  const notFound = !threadDetail && !showStatus && pathname !== "/";
  const canShowHistory = pathname === "/";
  const historyOpen = canShowHistory && historyRequested;
  const pageTitle = notFound ? t("Page not found", "页面不存在") : showStatus ? (service?.label() ?? t("Progress", "办理进度")) : t("Rental assistant", "租务助理");
  const previousRoute = useRef(route);
  const openFrom = useRef<HTMLAnchorElement | null>(null);
  const main = useRef<HTMLElement>(null);
  const intro = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    if (!historyOpen) return;
    const close = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !intro.current?.open) {
        setHistoryRequested(false);
        historyToggle.current?.focus();
      }
    };
    document.addEventListener("keydown", close);
    return () => document.removeEventListener("keydown", close);
  }, [historyOpen]);

  function openChat() {
    if (locationKey() !== "/") {
      history.pushState(null, "", "/");
      setRoute("/");
    }
    setHistoryRequested(false);
  }

  useEffect(() => {
    function sync() { setHistoryRequested(false); setRoute(locationKey()); }
    function onLink(event: MouseEvent) {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
      const link = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>("a[href]") : null;
      if (!link || link.target || link.hasAttribute("download")) return;
      const url = new URL(link.href);
      if (url.origin !== location.origin || url.hash) return;
      if (url.pathname !== "/" && url.pathname !== "/status" && !services.some((item) => item.legacyPath.test(url.pathname))) return;
      event.preventDefault();
      setHistoryRequested(false);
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
    <section className={styles.detail} key={route} aria-label={t("Request confirmation", "申请确认卡")}>
      <header className={styles.asideHeader}>
        <h2 tabIndex={-1} data-detail-heading>{t("Confirmation", "确认卡")}</h2>
        <span className={styles.detailActions}>
          {/* Closing only hides the card; the request itself is untouched. */}
          <a href="/" className={styles.iconAction} aria-label={t("Close the card and keep the request open", "关闭确认卡（不会取消申请）")}>
            <span className={styles.iconCircle} aria-hidden="true">
              <svg viewBox="0 0 24 24"><path d="M7 7l10 10M17 7L7 17" /></svg>
            </span>
            <small aria-hidden="true">{t("Close", "关闭")}</small>
          </a>
        </span>
      </header>
      <C03Page embedded onRequestChange={() => setRequestRevision((revision) => revision + 1)} />
    </section>
  ) : undefined;

  const historyControl = canShowHistory && (
    <button type="button" ref={historyToggle} className={styles.historyToggle}
      aria-expanded={historyOpen} aria-controls="workspace-history"
      onClick={() => setHistoryRequested(open => !open)}>
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3.5 10a8.5 8.5 0 1 1 .8 6.4M3.5 5v5h5M12 7.5v5l3.3 1.8"/></svg>
      {t("Chat history", "对话历史")}
    </button>
  );

  const statusDetail = showStatus && Page && service ? (
    <section key={route} className={styles.statusDetail} aria-label={service.label()}>
      <Page />
    </section>
  ) : undefined;

  return (
    <div className={styles.app}>
      <header className={styles.masthead}>
        <div className={styles.mastheadInner}>
          <a href="/" className={styles.brand} aria-label={t("ZRent rental assistant", "ZRent 租务助理")}>ZRent</a>
          <span className={styles.mastheadTools}>
            <span className={styles.languageSwitch} role="group" aria-label={t("Language", "界面语言")}>
              <button type="button" lang="en" aria-label="English" aria-pressed={locale === "en"} onClick={() => setLocale("en")}>EN</button>
              <button type="button" lang="zh-CN" aria-label="中文" aria-pressed={locale === "zh"} onClick={() => setLocale("zh")}>中</button>
            </span>
            <span className={styles.network}>{t("Concordium Testnet", "Concordium 测试网")}</span>
            <button type="button" className={styles.introButton} aria-label={t("About ZRent", "ZRent 是什么")} aria-haspopup="dialog"
              aria-controls="zrent-intro" onClick={() => intro.current?.showModal()}>
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9.5 9.25a2.5 2.5 0 1 1 3.4 2.33c-.55.21-.9.73-.9 1.32V14" /><path d="M12 17.25h.01" /></svg>
            </button>
          </span>
        </div>
        {/* Native modal dialog: Esc, inert page and focus return come from the browser; a backdrop click lands on the dialog itself. */}
        <dialog id="zrent-intro" ref={intro} className={styles.intro} aria-labelledby="zrent-intro-title"
          onClick={(event) => { if (event.target === event.currentTarget) event.currentTarget.close(); }}>
          <div className={styles.introBody}>
            <button type="button" className={styles.introClose} aria-label={t("Close introduction", "关闭简介")} onClick={() => intro.current?.close()}>
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 7l10 10M17 7L7 17" /></svg>
            </button>
            <h2 id="zrent-intro-title">{t("About ZRent", "ZRent 是什么")}</h2>
            <p>{t("ZRent helps you rent a home on Concordium Testnet. Use a proof from your wallet to check income eligibility privately. After moving in, use your residence credential for parking, anonymous reviews and facility bookings.", "ZRent 是运行在 Concordium 测试网上的租房平台。租客用钱包里的零知识（ZK）凭证完成收入预检、领取居住凭证，不用交出收入金额和证件原件；入住后，同一张居住凭证还能用来办停车、写匿名评价、订设施。")}</p>
            <h3>{t("Your rental journey", "租住流程")}</h3>
            <ol className={styles.introSteps}>
              <li>{t("Income pre-check", "收入预检")}</li>
              <li>{t("First rent payment", "首月付款")}</li>
              <li>{t("Confirm move-in", "物业确认搬入")}</li>
              <li>{t("Residence credential", "居住凭证")}</li>
              <li>{t("Resident parking", "居民停车")}</li>
              <li>{t("Facility booking", "设施预订")}</li>
            </ol>
            <h3>{t("Concordium technology", "用到的 Concordium 技术")}</h3>
            <ul className={styles.introTech}>
              <li><strong>Concordium Web3 ID</strong>{t(" verifies income and residency with zero-knowledge proofs.", " 用零知识证明核验收入和居住资格。")}</li>
              <li><strong>Agent Registry</strong>{t(" identifies the registered rental agent on chain.", "：租务 Agent 在链上登记，凭 Badge 核验后才能代办")}</li>
              <li><strong>{t("Testnet CCD payments", "测试网 CCD 付款")}</strong>{t(" let you review your first rent transfer in the block explorer.", "：首月租金链上转账，可在区块浏览器查到交易")}</li>
            </ul>
          </div>
        </dialog>
      </header>
      <div className={styles.layout}>
        <aside className={styles.sidebar}>
          <nav className={styles.sidebarNav} aria-label={t("Workspace navigation", "租务导航")}>
            <a href="/" aria-current={!showStatus && !notFound ? "page" : undefined}>
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 11.5a7.5 7.5 0 0 1-7.5 7.5H5l1.5-3.5A7.5 7.5 0 1 1 20 11.5Z"/><path d="M9 10h6m-6 4h4"/></svg>
              {t("Chat", "对话")}
            </a>
            <a href="/status" aria-current={showStatus ? "page" : undefined}>
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5H6a1 1 0 0 0-1 1v14h14V6a1 1 0 0 0-1-1h-2M9 3h6v4H9z"/><path d="m9 13 2 2 4-4"/></svg>
              {t("Progress", "办理进度")}
            </a>
          </nav>
        </aside>
        <main ref={main} className={styles.main}>
          <AgentPage active={!showStatus && !notFound} detail={detail} requestRevision={requestRevision}
            historyControl={historyControl} historyOpen={historyOpen} onOpenChat={openChat} />
          {showStatus && <StatusPage detail={statusDetail} title={pageTitle} view={statusDetail ? service?.id : undefined} />}
          {notFound && <NotFound />}
        </main>
      </div>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<React.StrictMode><App /></React.StrictMode>);
