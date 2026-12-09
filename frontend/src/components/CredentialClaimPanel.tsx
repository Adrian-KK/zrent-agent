import { useEffect, useRef, useState } from "react";
import * as claims from "../api/credentialClaims";
import { S2_USER_ID } from "../api/requests";
import { useLocale } from "../i18n";
import { classifyWalletError, type ConcordiumWallet } from "../wallet/concordium";
import {
  accountVerificationKey, addPreparedCredential, checkSelection, claimSigningError, ClaimError, type PreparedClaim,
  requireClaimWallet, validatePrepared, walletProof, type ClaimKind, type ClaimSession, type ClaimStatus,
} from "../wallet/credentialClaim";
import stage from "./StageTwo.module.css";

interface Progress extends ClaimSession { attempted: boolean; ackPending: boolean }
type WalletRequest = {
  prepared: PreparedClaim;
  wallet: ConcordiumWallet;
  userId: string;
} & ({step: "sign"; accountPublicKey: string} | {step: "add"; progress: Progress; attemptId: string});
type Activity = "idle" | "connecting" | "signing" | "adding" | "checking";
const notices: Record<string,[string,string]> = {
  wallet_missing: ["Install Concordium Wallet for Web on this computer, then return here to connect it.", "请在这台电脑安装 Concordium 浏览器钱包，然后回到此处连接。"],
  wallet_outdated: ["Update Concordium Wallet for Web to use Web3 ID credentials.", "请更新 Concordium 浏览器钱包以使用 Web3 ID 凭证。"],
  testnet_required: ["In the wallet menu, select Network → Testnet, then try again.", "请在钱包菜单中选择 Network → Testnet（测试网），然后重新领取。"],
  wallet_changed: ["The wallet account changed. Select the account you connected and retry.", "钱包账号已切换。请选择刚才连接的账号并重试。"],
  wallet_cancelled: ["The wallet request was closed. You can start again when ready.", "钱包操作已取消。准备好后可以再次领取。"],
  wallet_connect_failed: ["Could not connect to the wallet. Unlock Concordium Wallet for Web and try again.", "无法连接钱包，请解锁 Concordium 浏览器钱包后重试。"],
  wallet_account_lookup_failed: ["ZRent could not read this account on Testnet. Check that the account is active on Testnet, then retry here.", "网站暂未能读取这个测试网账户。请确认账号已在 Testnet 激活，然后在这里重试。"],
  wallet_sign_failed: ["The wallet did not sign the claim message. Open the wallet and try again.", "钱包未能签署领取消息，请打开钱包后重试。"],
  wallet_prompt_pending: ["Concordium reports another request is open. Finish or close it in the wallet, then sign here.", "钱包报告另一个请求仍然打开。请在钱包内完成或关闭它，再回来签署。"],
  wallet_connection_required: ["Unlock the wallet and connect the selected Testnet account to this ZRent site, then prepare the claim again.", "请解锁钱包，将选中的测试网账户连接到当前 ZRent 网站，再重新准备领取。"],
  wallet_connection_lost: ["The browser lost contact with the wallet extension. Reload this page and reconnect the wallet.", "浏览器与钱包扩展的连接已中断。请刷新此页并重新连接钱包。"],
  wallet_selection_check_failed: ["The wallet returned a signature, but its account or network could not be rechecked. Reconnect to continue.", "钱包已返回签名，但网页未能复核账号或网络。请重新连接。"],
  wallet_add_failed: ["The wallet could not add this credential. Check Web3 ID in your wallet and try again.", "钱包未能添加此凭证。请查看钱包中的 Web3 ID 后重试。"],
  account_unsupported: ["Use a Concordium Testnet account with one credential and one signing key.", "请使用仅含一个账户凭据和一把签名密钥的 Concordium 测试网账号。"],
  wallet_save_unconfirmed: ["The wallet did not confirm a save. Check its Web3 ID list and refresh registration below.", "钱包尚未确认保存。请查看钱包里的 Web3 ID 列表，并在下方刷新登记状态。"],
  reconciliation_required: ["The issuer is reconciling this registration. Check its status here before attempting another claim.", "签发方正在核对该登记。请在此查询进度。"],
  claim_unreachable: ["The claim service could not be reached. Recheck this claim when the connection returns.", "暂时连不上凭证领取服务。网络恢复后可在此重查。"],
  secure_origin_required: ["Open the ZRent HTTPS site directly in its own browser tab to connect your wallet.", "请在单独的浏览器标签页中直接打开 ZRent 的 HTTPS 网站，再连接钱包。"],
  claim_unavailable: ["ZRent could not complete this request. Try again in a moment.", "ZRent 暂时无法处理这次请求，请稍后重试。"],
  wallet_issuer_unavailable: ["Testnet issuance is temporarily unavailable on ZRent.", "ZRent 的测试网签发暂不可用。"],
  invitation_required: ["Open the invitation link provided by the test issuer, then connect the invited wallet.", "请打开测试签发方给你的邀请链接，再连接受邀钱包。"],
  invitation_invalid: ["This invitation is invalid, expired, or belongs to a different wallet. Ask the issuer for a new link.", "邀请无效、已过期或绑定其他钱包。请联系签发方获取新的邀请链接。"],
  invalid_template: ["The issuer returned a credential that does not match this claim. Contact the operator.", "签发方返回的凭证和本次领取不匹配。请联系管理员。"],
  invalid_holder: ["The wallet returned an unexpected Testnet credential holder. Check your wallet and retry.", "钱包返回的测试网凭证标识不匹配。请检查钱包后再试。"],
  issuer_reply_incomplete: ["The issuer response could not be verified. Refresh the registration before trying again.", "暂时无法确认签发结果。请先刷新登记状态。"],
  issuer_not_submitted: ["No registration was sent. Check the claim to retry wallet delivery.", "登记尚未发送。查询领取状态后可以重试添加凭证。"],
  issuance_retry_unavailable: ["The issuer could not confirm a safe retry. Check registration again.", "签发方仍在核实能否重试。请再次查询登记进度。"],
  issuance_attempt_changed: ["This wallet prompt has expired. Check the current claim.", "这个钱包请求已失效，请查询当前领取状态。"],
  payment_required: ["Confirm your first rent payment and move-in, then use the wallet that paid the lease.", "请先完成首月付款并确认入住，然后使用付款的钱包。"],
  account_not_verified: ["The account signature could not be verified. Check the selected Testnet account.", "无法核对账户签名。请检查所选的测试网账号。"],
  funding_limit: ["The issuer has reached its Testnet issuance limit. Contact the demo operator.", "测试网签发额度已用完，请联系演示管理员。"],
};
const stateCopy: Record<ClaimStatus["status"],[string,string]> = {
  authorized: ["Wallet account verified. Ready to add the credential.", "钱包账号已验证，可以添加凭证。"],
  issuing: ["The issuer is preparing the registration.", "签发方正在办理登记。"],
  not_submitted: ["The issuer confirmed that no registration was sent. You can retry with the same claim.", "签发方已确认登记未发送，可以用当前领取编号重试。"],
  submitted: ["Registration submitted to Concordium Testnet. Awaiting finality.", "登记交易已提交至 Concordium 测试网，等待最终确认。"],
  issued: ["Registration confirmed on Concordium Testnet.", "登记已在 Concordium 测试网确认。"],
  rejected: ["Registration was rejected. Contact the issuer with the claim ID.", "登记未获通过。请向签发方提供领取编号。"],
  reconciliation_required: notices.reconciliation_required,
};
Object.assign(notices, {
  credential_claim_denied: notices.invitation_invalid,
  paid_occupancy_required: notices.payment_required,
  invalid_wallet_account: notices.account_unsupported,
  wallet_signature_invalid: notices.account_not_verified,
  demo_income_limit: notices.funding_limit,
  issuer_receipt_mismatch: notices.issuer_reply_incomplete,
  issuer_registry_changed: ["This claim uses the previous issuer registry. Contact the operator with your claim ID.", "此领取记录使用旧注册表。请向管理员提供领取编号。"],
  issuer_delivery_unavailable: notices.issuer_reply_incomplete,
  wallet_holder_changed: notices.wallet_save_unconfirmed,
  wallet_verification_unavailable: notices.claim_unreachable,
  wallet_challenge_expired: ["The wallet message expired. Start again to get a fresh message.", "签名消息已过期，请重新连接并签署新消息。"],
  credential_claim_expired: ["This credential has expired. Contact the issuer to renew it.", "该凭证已过期，请联系签发方续期。"],
  credential_claim_not_found: ["This claim could not be found. Use your original browser or reopen the invitation.", "找不到本次领取，请使用原浏览器或重新打开邀请链接。"],
  credential_already_claimed: ["A claim already exists for this wallet or lease. Reopen it in the original browser.", "这个钱包或租约已有领取记录，请在原浏览器中查看。"],
  credential_already_issued: ["This lease already has a credential. Check Web3 ID in the original wallet.", "该租约已签发凭证，请在原钱包的 Web3 ID 中查看。"],
  issuance_conflict: ["Another registration is in progress for this lease. Refresh the original claim or contact the issuer.", "此租约已有登记正在办理，请刷新原领取记录或联系签发方。"],
});
function restore(key: string): Progress | null {
  try {
    const p = JSON.parse(sessionStorage.getItem(key) || "null");
    return p && typeof p.claimSession === "string" && typeof p.claimId === "string" ? p : null;
  } catch { return null; }
}

export function CredentialClaimPanel({kind, userId = S2_USER_ID, onRefresh, incomeNext}: {
  kind: ClaimKind; userId?: string; onRefresh?: () => void;
  incomeNext?: {label: string; onClick: () => void; disabled: boolean};
}) {
  const {t} = useLocale();
  const key = "zrent:credential:" + userId + ":" + kind;
  const [progress, setProgress] = useState<Progress | null>(() => restore(key));
  const [state, setState] = useState<ClaimStatus | null>(null);
  const [error, setError] = useState("");
  const [connectedAccount, setConnectedAccount] = useState("");
  const [walletRequest, setWalletRequest] = useState<WalletRequest | null>(null);
  const [activity, setActivity] = useState<Activity>("idle");
  const [invitation] = useState(() => new URLSearchParams(location.hash.slice(1)).get("invite") || undefined);
  const lock = useRef(false);
  const current = useRef(progress);
  const busy = activity !== "idle";
  const income = kind === "income";

  useEffect(() => {
    if (!invitation) return;
    const url = new URL(location.href);
    const fragment = new URLSearchParams(url.hash.slice(1));
    fragment.delete("invite");
    url.hash = fragment.toString();
    history.replaceState(history.state, "", url);
  }, [invitation]);

  function remember(p: Progress, finished = false) {
    current.current = p;
    setProgress(p);
    try {
      if (finished) sessionStorage.removeItem(key);
      else sessionStorage.setItem(key, JSON.stringify(p));
    } catch { /* In-memory status still works if browser storage is disabled. */ }
  }
  async function read(p: Progress) {
    let result = await claims.status(userId, p);
    if (p.ackPending && !result.walletSaved && (result.status === "submitted" || result.status === "issued")) {
      result = await claims.saved(userId, p);
    }
    if (!Object.prototype.hasOwnProperty.call(stateCopy, result.status) || typeof result.walletSaved !== "boolean") throw new ClaimError("issuer_reply_incomplete");
    setState(result);
    remember({...p, ackPending: p.ackPending && !result.walletSaved, attempted: result.status !== "authorized"}, result.walletSaved && result.status === "issued");
    if (result.status === "issued") onRefresh?.();
    return result;
  }
  async function run(checkOnly: boolean) {
    if (lock.current) return;
    lock.current = true;
    setError("");
    setActivity(checkOnly ? "checking" : "connecting");
    let interruptedStep = "claim_unavailable";
    try {
      const pending = walletRequest?.userId === userId && walletRequest.prepared.kind === kind ? walletRequest : null;
      const previous = current.current;
      if (checkOnly) {
        if (previous) await read(previous);
        return;
      }
      if (!window.isSecureContext || window.top !== window.self) throw new ClaimError("secure_origin_required");
      if (!pending) {
        const wallet = window.concordium;
        interruptedStep = "wallet_connect_failed";
        const account = await requireClaimWallet(wallet);
        setConnectedAccount(account);
        if (!wallet?.signMessage) throw new ClaimError("wallet_outdated");
        interruptedStep = "claim_unavailable";
        const prepared = await claims.prepare(userId, kind, account, invitation);
        validatePrepared(prepared, kind, account);
        if (previous?.claimId === prepared.claimId) {
          let status = await read(previous);
          if (status.status === "not_submitted" && status.attemptId) {
            await claims.retry(userId, previous, status.attemptId);
            status = await read(previous);
          }
          if (status.status !== "authorized" || status.walletSaved) return;
          setWalletRequest({step: "add", wallet, prepared, userId, progress: previous,
            attemptId: status.attemptId || previous.claimId});
          return;
        }
        interruptedStep = "wallet_account_lookup_failed";
        const accountPublicKey = await accountVerificationKey(wallet, account, () => claims.lookupAccountKey(userId, prepared.claimId));
        await checkSelection(wallet, account);
        setWalletRequest({step: "sign", wallet, prepared, accountPublicKey, userId});
        return;
      }
      const {wallet, prepared} = pending;
      const account = prepared.walletAccount;
      if (wallet !== window.concordium) throw new ClaimError("wallet_changed");
      let p: Progress;
      let attemptId: string | undefined;
      if (pending.step === "add") {
        p = pending.progress;
        attemptId = pending.attemptId;
        setWalletRequest(null);
      } else {
        if (Date.parse(prepared.expiresAt) <= Date.now()) throw new ClaimError("wallet_challenge_expired");
        if (!wallet.signMessage) throw new ClaimError("wallet_outdated");
        setActivity("signing");
        // Start signing directly from the click once wallet account lookup has finished.
        let signature: Awaited<ReturnType<NonNullable<ConcordiumWallet["signMessage"]>>>;
        try { signature = await wallet.signMessage(account, prepared.challenge); }
        catch (reason) { throw claimSigningError(reason); }
        setWalletRequest(null);
        interruptedStep = "wallet_selection_check_failed";
        await checkSelection(wallet, account);
        interruptedStep = "claim_unavailable";
        const {claimSession} = await claims.authorize(userId, prepared, signature, pending.accountPublicKey, invitation);
        if (!claimSession || typeof claimSession !== "string") throw new ClaimError("issuer_reply_incomplete");
        p = {claimId: prepared.claimId, claimSession, attempted:false, ackPending:false};
        remember(p);
        const status = await read(p);
        if (status.status !== "authorized" || status.walletSaved) return;
        attemptId = status.attemptId;
      }
      setActivity("adding");
      interruptedStep = "wallet_add_failed";
      await addPreparedCredential(wallet, prepared, async holderDid => {
        remember({...p, attempted:true});
        setState(null);
        const issued = await claims.issue(userId, p, holderDid, attemptId);
        return walletProof(issued, prepared.credential);
      });
      const confirmed = {...p, attempted:true, ackPending:true};
      remember(confirmed);
      interruptedStep = "claim_unavailable";
      await read(confirmed);
    } catch (err) {
      if (current.current?.attempted && !checkOnly && interruptedStep === "wallet_add_failed") {
        // The extension may wrap our callback error. Read the issuer's recorded outcome.
        try {
          if ((await read(current.current)).status === "not_submitted") return;
        } catch { /* Keep the original wallet error if status cannot be fetched. */ }
      }
      if (err instanceof ClaimError && !["wallet_prompt_pending", "wallet_sign_failed", "wallet_cancelled"].includes(err.message)) {
        setWalletRequest(null);
      }
      if (err instanceof ClaimError && ["credential_claim_not_found", "credential_claim_denied"].includes(err.message) && current.current) {
        try { sessionStorage.removeItem(key); } catch { /* The tab can still recover in memory. */ }
        current.current = null;
        setProgress(null);
        setState(null);
      }
      if (err instanceof ClaimError) setError(err.message);
      else if (classifyWalletError(err).kind === "cancelled") setError(current.current?.attempted ? "wallet_save_unconfirmed" : "wallet_cancelled");
      else setError(current.current?.attempted ? "wallet_save_unconfirmed" : interruptedStep);
    } finally { lock.current = false; setActivity("idle"); }
  }

  const canRetry = state?.status === "not_submitted" && !!state.attemptId;
  const canAdd = canRetry || (!progress?.attempted && !state?.walletSaved && (!state || state.status === "authorized"));
  const readyForPrecheck = income && state?.status === "issued" && state.walletSaved;
  const notice = notices[error];
  const transaction = /^[0-9a-f]{64}$/i.test(state?.transactionHash || "") ? state?.transactionHash : null;

  return <section className={stage.card} aria-label={t("Wallet credential", "钱包凭证")}>
    <span className={stage.tag}>Concordium Testnet</span>
    <h3 className={stage.title}>{income ? t("Get a test income credential", "领取测试收入凭证") : t("Add your Residence credential", "领取居住凭证")}</h3>
    <p className={stage.subtitle}>{income
      ? t("The issuer supplies a sample income for this demo. Save the credential in your wallet to prove a room’s income requirement.", "签发方为本次演示提供模拟收入。将凭证保存到钱包后，即可证明是否达到房源的收入要求。")
      : t("Connect the wallet used for your confirmed lease payment. Your credential identifies the building on your move-in record.", "请连接已确认租约付款所用的钱包。居住凭证会绑定入住记录中的楼栋。")}</p>
    <details><summary>{t("Set up my first wallet", "首次使用，设置钱包")}</summary>
      <ol><li>{t("Install Concordium Wallet for Web in a desktop browser and choose Testnet.", "在电脑浏览器安装 Concordium Wallet for Web，然后选择 Testnet（测试网）。")}</li>
        <li>{t("In the wallet, create an identity with Concordium testnet IP, then create an account.", "在钱包中选择 Concordium testnet IP 创建测试身份，然后创建账号。")}</li>
        {income && <li>{t("For the later rent payment, select the account and open Activity → Request CCD.", "为后续租金测试准备 CCD：选中该账号，点击 Activity → Request CCD。")}</li>}
        <li>{t("Return here, connect your account, sign the claim message and approve adding the credential.", "回到本页连接账号，签署领取消息，然后同意将凭证加入钱包。")}</li></ol>
      <a className={stage.link} href="https://docs.concordium.com/en/mainnet/docs/browser-wallet/setup-browser-wallet.html" target="_blank" rel="noreferrer">{t("Official wallet setup guide ↗", "官方钱包设置指南 ↗")}</a>
    </details>
    {progress && <div className={stage.bannerWaiting} role="status">
      <strong>{state ? t(...stateCopy[state.status]) : t("A claim is in progress.", "已有一笔领取正在办理。")}</strong>
      {(progress.attempted || state?.walletSaved) && <span>{state?.walletSaved || progress.ackPending
        ? t("Wallet save confirmed.", "钱包已确认保存。") : t("Wallet save has not been confirmed.", "暂未收到钱包保存确认。")}</span>}
      <small>{t("Claim ID", "领取编号")} · {progress.claimId}</small>
      {transaction && <a className={stage.link} target="_blank" rel="noreferrer" href={"https://ccdexplorer.io/testnet/transaction/" + transaction}>{t("View registration transaction ↗", "查看登记交易 ↗")}</a>}
    </div>}
    {error && <p className={stage.bannerWarn} role="alert">{notice ? t(...notice) : t("ZRent could not complete this step. Contact the operator with this code.", "ZRent 未能完成这一步。可向管理员提供该错误代码。")}{/^[\w-]{1,80}$/.test(error) && <small>{error}</small>}</p>}
    {error === "invitation_required" && connectedAccount && <details>
      <summary>{t("Details for requesting an invitation", "向签发方申请邀请所需的信息")}</summary>
      <dl className={stage.rows}>
        <div><dt>{t("Visitor ID for this browser", "本浏览器的访客编号")}</dt><dd className={stage.mono}>{userId}</dd></div>
        <div><dt>{t("Public Testnet account", "公开的测试网账号")}</dt><dd className={stage.mono}>{connectedAccount}</dd></div>
      </dl>
    </details>}
    <div className={stage.actions}>
      {readyForPrecheck && incomeNext && <button type="button" className={stage.primary} disabled={incomeNext.disabled} onClick={incomeNext.onClick}>{incomeNext.label} →</button>}
      {readyForPrecheck && !incomeNext && <a className={stage.primary} href="/">{t("Start a new income pre-check in chat", "回到对话发起新的收入预检")} →</a>}
      {canAdd && <button type="button" disabled={busy} className={stage.primary} onClick={() => void run(false)}>
        {activity === "connecting" ? t("Connecting…", "正在连接…") : activity === "signing" ? t("Approve the message in your wallet…", "请在钱包中签署领取消息…")
          : activity === "adding" ? t("Approve in your wallet…", "请在钱包中确认添加…")
          : walletRequest?.userId === userId && walletRequest.prepared.kind === kind
            ? walletRequest.step === "add" ? t("Add credential to wallet", "添加凭证到钱包") : t("Sign claim message", "签署领取消息")
          : canRetry ? t("Retry wallet delivery", "重新添加到钱包")
          : t("Connect wallet and claim", "连接钱包并领取")}</button>}
      {progress && <button type="button" disabled={busy} className={stage.secondary} onClick={() => void run(true)}>
        {activity === "checking" ? t("Checking…", "正在查询…") : t("Check registration", "查询登记进度")}</button>}
    </div>
  </section>;
}
