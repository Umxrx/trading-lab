const GH_API = "https://api.github.com";
const GH_API_VERSION = "2026-03-10";
const USER_AGENT = "trading-lab-v5-telegram-worker";

function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const enc = new TextEncoder();
  const ab = enc.encode(a);
  const bb = enc.encode(b);
  if (ab.length !== bb.length) return false;
  let diff = 0;
  for (let i = 0; i < ab.length; i++) {
    diff |= ab[i] ^ bb[i];
  }
  return diff === 0;
}

function escapeHtml(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function ghHeaders(env) {
  return {
    Accept: "application/vnd.github+json",
    Authorization: `Bearer ${env.GITHUB_PAT}`,
    "X-GitHub-Api-Version": GH_API_VERSION,
    "User-Agent": USER_AGENT,
    "Content-Type": "application/json",
  };
}

async function getExecutionMode(env) {
  const url = `${GH_API}/repos/${env.GITHUB_REPO}/actions/variables/HL_EXECUTION_MODE`;
  const resp = await fetch(url, { method: "GET", headers: ghHeaders(env) });
  if (resp.status === 404) return "PAPER";
  if (!resp.ok) {
    const body = await resp.text();
    throw new Error(`GitHub GET variable failed (${resp.status}): ${body.slice(0, 160)}`);
  }
  const data = await resp.json();
  return String(data.value || "PAPER").trim().toUpperCase();
}

async function setExecutionMode(env, newMode) {
  const mode = String(newMode).trim().toUpperCase();
  if (!["PAPER", "LIVE", "TESTNET"].includes(mode)) {
    throw new Error(`Unsupported mode: ${mode}`);
  }
  const patchUrl = `${GH_API}/repos/${env.GITHUB_REPO}/actions/variables/HL_EXECUTION_MODE`;
  const payload = JSON.stringify({ name: "HL_EXECUTION_MODE", value: mode });
  let resp = await fetch(patchUrl, {
    method: "PATCH",
    headers: ghHeaders(env),
    body: payload,
  });
  if (resp.status === 404) {
    const postUrl = `${GH_API}/repos/${env.GITHUB_REPO}/actions/variables`;
    resp = await fetch(postUrl, {
      method: "POST",
      headers: ghHeaders(env),
      body: payload,
    });
  }
  if (!resp.ok) {
    const body = await resp.text();
    throw new Error(`GitHub set variable failed (${resp.status}): ${body.slice(0, 160)}`);
  }
  return mode;
}

async function dispatchWorkflow(env, inputs = {}) {
  const workflowFile = env.GITHUB_WORKFLOW_FILE || "scanner_v5.yml";
  const ref = env.GITHUB_REF || "main";
  const url = `${GH_API}/repos/${env.GITHUB_REPO}/actions/workflows/${workflowFile}/dispatches`;
  const resp = await fetch(url, {
    method: "POST",
    headers: ghHeaders(env),
    body: JSON.stringify({ ref, inputs }),
  });
  if (!resp.ok) {
    const body = await resp.text();
    throw new Error(`GitHub dispatch failed (${resp.status}): ${body.slice(0, 160)}`);
  }
}

async function tgCall(env, method, payload) {
  const url = `https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`;
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || data.ok === false) {
    const desc = String(data.description || resp.statusText || "");
    if (desc.toLowerCase().includes("message is not modified")) return data;
    throw new Error(`Telegram ${method} failed: ${desc.slice(0, 160)}`);
  }
  return data;
}

function buildPanelView(mode, statusLine = "") {
  const isLive = mode === "LIVE";
  const modeLabel = isLive ? "LIVE  (Auto-Trading Active)" : `${mode}  (Auto-Trading Paused)`;
  const modeToggleBtn = isLive
    ? { text: "Pause -> PAPER", callback_data: "mode:PAPER" }
    : { text: "Enable LIVE", callback_data: "ask:LIVE" };

  const lines = [
    `<b>V5 CONTROL PANEL</b>  |  <code>${escapeHtml(mode)}</code>`,
    `<i>Mode: ${escapeHtml(modeLabel)}</i>`,
  ];
  if (statusLine) {
    lines.push("", statusLine);
  }
  lines.push(
    "",
    "<code>/menu</code> Panel  •  <code>/status</code> Brief  •  <code>/doctor</code> Health",
    "<code>/pause</code> Paper  •  <code>/live</code> Live   •  <code>/kill</code> Flatten"
  );

  const reply_markup = {
    inline_keyboard: [
      [
        { text: "Status Brief", callback_data: "act:status_brief" },
        { text: "API Doctor", callback_data: "act:doctor" },
      ],
      [
        modeToggleBtn,
        { text: "Cancel Entries", callback_data: "act:cancel_entries" },
      ],
      [
        { text: "Kill-Switch (Flatten All)", callback_data: "ask:KILL" },
        { text: "Refresh", callback_data: "panel:refresh" },
      ],
    ],
  };

  return { text: lines.join("\n"), reply_markup };
}

function buildConfirmView(kind) {
  if (kind === "LIVE") {
    return {
      text: [
        "<b>CONFIRM LIVE MODE</b>",
        "",
        "Switching <code>HL_EXECUTION_MODE</code> to <b>LIVE</b> authorizes real Hyperliquid Maker orders on the next 30m signal.",
      ].join("\n"),
      reply_markup: {
        inline_keyboard: [
          [
            { text: "CONFIRM: Enable LIVE", callback_data: "mode:LIVE" },
            { text: "Cancel", callback_data: "panel:refresh" },
          ],
        ],
      },
    };
  }

  return {
    text: [
      "<b>CONFIRM EMERGENCY KILL-SWITCH</b>",
      "",
      "This will immediately cancel <b>ALL</b> resting orders and market-close <b>ALL</b> open Hyperliquid positions.",
    ].join("\n"),
    reply_markup: {
      inline_keyboard: [
        [
          { text: "CONFIRM: FLATTEN ALL", callback_data: "act:emergency_flatten_all" },
          { text: "Abort", callback_data: "panel:refresh" },
        ],
      ],
    },
  };
}

async function handleMessage(env, msg) {
  const chatId = msg.chat.id;
  const raw = String(msg.text || "").trim();
  if (!raw.startsWith("/")) return;

  const parts = raw.split(/\s+/);
  const cmd = parts[0].split("@")[0].toLowerCase();

  if (cmd === "/start" || cmd === "/menu") {
    const mode = await getExecutionMode(env);
    const view = buildPanelView(mode);
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      text: view.text,
      parse_mode: "HTML",
      reply_markup: view.reply_markup,
    });
    return;
  }

  if (cmd === "/help") {
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      parse_mode: "HTML",
      text: [
        "<b>V5 BOT COMMANDS</b>",
        "",
        "<code>/menu</code>           Open button control panel",
        "<code>/status</code>         Dispatch V5 30m/4H status brief",
        "<code>/doctor</code>         Run Hyperliquid API &amp; balance check",
        "<code>/pause</code>          Switch mode to PAPER (safe)",
        "<code>/live</code>           Switch mode to LIVE (with confirm)",
        "<code>/cancel</code>         Cancel resting entry limits only",
        "<code>/kill</code>           Emergency flatten all (with confirm)",
        "<code>/cash -5 note</code>   Record manual cash adjustment",
      ].join("\n"),
    });
    return;
  }

  if (cmd === "/status") {
    await dispatchWorkflow(env, { action: "status_brief" });
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      parse_mode: "HTML",
      text: "<b>Queued:</b> V5 Status Brief <i>(arrives in ~25–40s)</i>",
    });
    return;
  }

  if (cmd === "/doctor") {
    await dispatchWorkflow(env, { action: "doctor" });
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      parse_mode: "HTML",
      text: "<b>Queued:</b> Hyperliquid API Doctor <i>(arrives in ~25–40s)</i>",
    });
    return;
  }

  if (cmd === "/pause") {
    const mode = await setExecutionMode(env, "PAPER");
    const view = buildPanelView(mode, "<b>Updated:</b> Switched to <code>PAPER</code>. Live entries paused.");
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      parse_mode: "HTML",
      text: view.text,
      reply_markup: view.reply_markup,
    });
    return;
  }

  if (cmd === "/live") {
    const view = buildConfirmView("LIVE");
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      parse_mode: "HTML",
      text: view.text,
      reply_markup: view.reply_markup,
    });
    return;
  }

  if (cmd === "/cancel") {
    await dispatchWorkflow(env, { action: "cancel_entries" });
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      parse_mode: "HTML",
      text: "<b>Queued:</b> Cancel resting entry limits <i>(active Stop-Losses untouched)</i>",
    });
    return;
  }

  if (cmd === "/kill") {
    const view = buildConfirmView("KILL");
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      parse_mode: "HTML",
      text: view.text,
      reply_markup: view.reply_markup,
    });
    return;
  }

  if (cmd === "/cash") {
    const amt = Number(parts[1]);
    if (!Number.isFinite(amt) || Math.abs(amt) < 1e-6) {
      await tgCall(env, "sendMessage", {
        chat_id: chatId,
        parse_mode: "HTML",
        text: "Usage: <code>/cash -5 profit_skim</code> or <code>/cash 20 topup</code>",
      });
      return;
    }
    const note = parts.slice(2).join(" ").slice(0, 60) || "telegram_cashflow";
    await dispatchWorkflow(env, {
      action: "scan",
      cash_adjust_usd: String(amt),
      cash_note: note,
    });
    await tgCall(env, "sendMessage", {
      chat_id: chatId,
      parse_mode: "HTML",
      text: `<b>Queued:</b> Cash adjustment <code>${amt > 0 ? "+" : ""}${amt} USD</code> <i>(${escapeHtml(note)})</i>`,
    });
  }
}

async function handleCallback(env, cb) {
  const chatId = cb.message.chat.id;
  const messageId = cb.message.message_id;
  const data = String(cb.data || "");

  await tgCall(env, "answerCallbackQuery", { callback_query_id: cb.id });

  if (data === "panel:refresh") {
    const mode = await getExecutionMode(env);
    const view = buildPanelView(mode, "<i>Status refreshed.</i>");
    await tgCall(env, "editMessageText", {
      chat_id: chatId,
      message_id: messageId,
      parse_mode: "HTML",
      text: view.text,
      reply_markup: view.reply_markup,
    });
    return;
  }

  if (data === "ask:LIVE" || data === "ask:KILL") {
    const view = buildConfirmView(data === "ask:LIVE" ? "LIVE" : "KILL");
    await tgCall(env, "editMessageText", {
      chat_id: chatId,
      message_id: messageId,
      parse_mode: "HTML",
      text: view.text,
      reply_markup: view.reply_markup,
    });
    return;
  }

  if (data === "mode:PAPER" || data === "mode:LIVE") {
    const target = data.split(":")[1];
    const mode = await setExecutionMode(env, target);
    const note =
      mode === "LIVE"
        ? "<b>Updated:</b> <code>HL_EXECUTION_MODE = LIVE</code>. Auto-trading active."
        : "<b>Updated:</b> <code>HL_EXECUTION_MODE = PAPER</code>. Auto-trading paused.";
    const view = buildPanelView(mode, note);
    await tgCall(env, "editMessageText", {
      chat_id: chatId,
      message_id: messageId,
      parse_mode: "HTML",
      text: view.text,
      reply_markup: view.reply_markup,
    });
    return;
  }

  if (data.startsWith("act:")) {
    const action = data.slice(4);
    const inputs =
      action === "emergency_flatten_all"
        ? { action, confirm_emergency: "CLOSE" }
        : { action };
    await dispatchWorkflow(env, inputs);
    const mode = await getExecutionMode(env);
    const labels = {
      status_brief: "Status Brief",
      doctor: "API Doctor",
      cancel_entries: "Cancel Entry Limits",
      emergency_flatten_all: "EMERGENCY FLATTEN ALL",
    };
    const label = labels[action] || action;
    const view = buildPanelView(
      mode,
      `<b>Dispatched:</b> ${escapeHtml(label)} <i>(GitHub Actions running, ~25–40s)</i>`
    );
    await tgCall(env, "editMessageText", {
      chat_id: chatId,
      message_id: messageId,
      parse_mode: "HTML",
      text: view.text,
      reply_markup: view.reply_markup,
    });
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/health") {
      return new Response("V5 Telegram Control Webhook OK", { status: 200 });
    }
    if (request.method !== "POST") {
      return new Response("Not Found", { status: 404 });
    }

    const secretHeader = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
    if (!env.TELEGRAM_WEBHOOK_SECRET || !timingSafeEqual(secretHeader, env.TELEGRAM_WEBHOOK_SECRET)) {
      return new Response("Unauthorized", { status: 401 });
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("Bad Request", { status: 400 });
    }

    const chatId = update?.message?.chat?.id ?? update?.callback_query?.message?.chat?.id;
    if (!chatId || String(chatId) !== String(env.TELEGRAM_CHAT_ID)) {
      return new Response("OK", { status: 200 });
    }

    try {
      if (update.callback_query) {
        await handleCallback(env, update.callback_query);
      } else if (update.message) {
        await handleMessage(env, update.message);
      }
    } catch (err) {
      try {
        await tgCall(env, "sendMessage", {
          chat_id: chatId,
          parse_mode: "HTML",
          text: `<b>CONTROL ERROR</b>\n<code>${escapeHtml(err?.message || String(err)).slice(0, 400)}</code>`,
        });
      } catch {
        // Prevent Telegram retry storms on secondary error
      }
    }

    return new Response("OK", { status: 200 });
  },
};