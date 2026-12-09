import type { IssuanceStage, Residency } from "../api/residency";

interface ResidencyView {
  badge: string;
  title: string;
  body: string;
  step: number;
}

const pendingView: Record<IssuanceStage, ResidencyView> = {
  record_unverified: {
    badge: "待核对原回执", title: "原签发记录缺少核验回执", step: 2,
    body: "请联系签发方核对原登记交易并补全回执。保留当前申请即可，无需再次付款或提交签发申请。",
  },
  awaiting_issuer: {
    badge: "等待签发方", title: "已提交，等待签发方领取申请", step: 1,
    body: "申请已保存。签发方领取后，会为你的测试网钱包办理凭证登记。若长时间没有进展，请联系物业核对签发任务。",
  },
  issuer_claimed: {
    badge: "签发方已领取", title: "签发方正在办理登记", step: 1,
    body: "请按签发方的指引，使用领取凭证的 Concordium 测试网钱包完成登记。签发方提交登记交易后，这里会更新。",
  },
  awaiting_finality: {
    badge: "等待链上确认", title: "登记交易已提交", step: 2,
    body: "系统正在核对 Concordium 测试网的最终结果。你可以离开此页，稍后回来查看同一笔申请。",
  },
  registration_rejected: {
    badge: "登记未通过", title: "上一次登记未通过核验", step: 1,
    body: "入住记录和签发申请已保留。请联系签发方核对原交易，并在同一申请上重新办理登记。",
  },
};

export function residencyView(residency: Residency): ResidencyView {
  switch (residency.credentialStatus) {
    case "issued":
      return { badge: "已签发", title: "居住凭证已签发", step: 3,
        body: "链上登记已确认。请在领取时使用的 Concordium 测试网钱包中查看居住凭证。" };
    case "revoked":
      return { badge: "已撤销", title: "这张居住凭证已撤销", step: -1,
        body: "当前凭证无法办理住户服务。如需重新取得凭证，请联系物业核对租约和居住资格。" };
    case "pending_issuance": {
      const view = residency.issuanceStage ? pendingView[residency.issuanceStage] : undefined;
      const current = view ?? { badge: "等待签发", title: "已提交居住凭证申请", step: 1,
        body: "入住已确认。等待签发方办理登记，系统收到链上结果后会更新此页。" };
      return residency.issuerTrackingEnabled === false && residency.issuanceStage !== "record_unverified" ? {
        ...current, badge: "签发服务待配置",
        body: "申请已保存，但当前服务未启用签发跟踪。请联系演示管理员恢复服务，然后刷新进度，无需重复提交申请。",
      } : current;
    }
    default:
      return residency.occupancyStatus === "confirmed"
        ? { badge: "待申请", title: "已确认入住，可申请居住凭证", step: 1,
          body: "提交后，签发方将为当前入住记录办理测试网凭证登记。" }
        : { badge: "待确认入住", title: "确认入住并申请居住凭证", step: 0,
          body: "完成首月付款并实际搬入后，在这里确认入住。系统会核对租约与付款记录，再为你建立签发申请。" };
  }
}
