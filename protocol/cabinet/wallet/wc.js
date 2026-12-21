// WalletConnect v2 для Cosmos: подпись на телефоне (Keplr, Leap, Cosmostation).
//
// Методы — из спецификации WalletConnect для Cosmos:
// cosmos_getAccounts, cosmos_signDirect. Сеть — cosmos:<chain-id>.
// Подгружается лениво: SignClient тяжёлый, а нужен не всем.

import SignClient from "@walletconnect/sign-client";
import { fromBase64 } from "@cosmjs/encoding";
import { WC_APPS, signDocFromWc, signDocToWc } from "./wallet.js";

let clientP = null;
const STORE = "cabinetWcTopic";

function getClient(projectId) {
  if (!clientP) {
    clientP = SignClient.init({
      projectId,
      metadata: {
        name: "Кубик — кабинет",
        description: "Узлы, имена .axm и агенты на Axiome",
        url: location.origin,
        icons: [location.origin + "/static/icon.png"],
      },
    });
  }
  return clientP;
}

// ui.onUri(uri, links) — показать ссылки «открыть в Keplr/Leap/…» и QR.
// В Telegram ссылку надо открывать через Telegram.WebApp.openLink.
export async function connect(info, projectId, ui = {}) {
  if (!projectId) throw new Error("WalletConnect не настроен: на сервере нет WC_PROJECT_ID");
  const client = await getClient(projectId);
  const ns = "cosmos:" + info.chainId;
  const methods = ["cosmos_getAccounts", "cosmos_signDirect", "cosmos_signAmino"];

  let session = null;
  const saved = localStorage.getItem(STORE);
  if (saved) {
    session = client.session.getAll().find(s => s.topic === saved &&
      (s.namespaces.cosmos?.chains || []).includes(ns)) || null;
  }
  if (!session) {
    const { uri, approval } = await client.connect({
      // optional, а не required: так кошелёк не отвергает сессию целиком,
      // если чего-то из списка не умеет.
      optionalNamespaces: { cosmos: { chains: [ns], methods, events: [] } },
    });
    if (uri && ui.onUri) {
      const links = Object.fromEntries(Object.entries(WC_APPS).map(([k, a]) => [k, a.link(uri)]));
      ui.onUri(uri, links);
    }
    session = await approval();
    localStorage.setItem(STORE, session.topic);
    if (ui.onApproved) ui.onApproved();
  }
  const topic = session.topic;
  const req = (method, params) => client.request({ topic, chainId: ns, request: { method, params } });

  let accounts = null;
  return {
    async getAccounts() {
      if (!accounts) {
        const r = await req("cosmos_getAccounts", {});
        accounts = r.map(a => ({ address: a.address, algo: a.algo || "secp256k1", pubkey: fromBase64(a.pubkey) }));
      }
      return accounts;
    },
    async signDirect(signerAddress, signDoc) {
      const r = await req("cosmos_signDirect", { signerAddress, signDoc: signDocToWc(signDoc) });
      return { signed: signDocFromWc(r.signed), signature: r.signature };
    },
    async disconnect() {
      localStorage.removeItem(STORE);
      await client.disconnect({ topic, reason: { code: 6000, message: "отключено в кабинете" } }).catch(() => {});
    },
  };
}
