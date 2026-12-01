// Cloudflare Worker relay for running the bot on Hugging Face.
// - Hugging Face Spaces block api.telegram.org, so the bot's Telegram calls go through here.
// - Hugging Face rate-limits (429) calls from one Space to another, so the bot <-> backend
//   calls go through here too (they then come from Cloudflare instead of Hugging Face).
//
// Bot settings:     TELEGRAM_API_URL = <worker>   BACKEND_URL = <worker>
// Backend settings: BOT_NOTIFY_URL   = <worker>/internal/notify

const TELEGRAM = "https://api.telegram.org";
const BACKEND = "https://dagidev-teleexamai.hf.space"; // FastAPI backend Space
const BOT = "https://dagiteferi2011-teleexam-bot.hf.space"; // bot Space

// Only these bots may use the Telegram relay (the number before ":" in the bot token).
const ALLOWED_BOT_IDS = ["8515773161"]; // @TeleExamAI_bot

export default {
  async fetch(request) {
    const url = new URL(request.url);
    const path = url.pathname;
    let origin;

    const telegram = path.match(/^\/(?:file\/)?bot(\d+):[A-Za-z0-9_-]+\//);
    if (telegram) {
      if (!ALLOWED_BOT_IDS.includes(telegram[1])) return new Response("Not found", { status: 404 });
      origin = TELEGRAM;
    } else if (path.startsWith("/api/")) {
      origin = BACKEND; // bot -> backend (the backend checks X-Telegram-Secret)
    } else if (path.startsWith("/internal/")) {
      origin = BOT; // backend -> bot relay (the bot checks X-Telegram-Secret)
    } else {
      return new Response("Not found", { status: 404 });
    }
    return fetch(new Request(origin + path + url.search, request));
  },
};
