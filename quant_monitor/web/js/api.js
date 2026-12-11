// 后端 REST API 的薄封装。接口文档见 /api/docs。

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function request(method, path, body) {
  let response;
  try {
    response = await fetch("/api" + path, {
      method,
      headers: body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (error) {
    throw new ApiError("无法连接本地服务，请确认程序仍在运行", 0);
  }
  let payload = null;
  try {
    payload = await response.json();
  } catch (error) {
    /* 非 JSON 响应 */
  }
  if (!response.ok) {
    const message = payload && payload.error ? payload.error.message : "请求失败（" + response.status + "）";
    throw new ApiError(message, response.status);
  }
  return payload;
}

function query(params) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value !== undefined && value !== null && value !== "") search.set(key, value);
  }
  const text = search.toString();
  return text ? "?" + text : "";
}

export const api = {
  status: () => request("GET", "/status"),
  syncState: () => request("GET", "/sync"),
  startSync: (force = false) => request("POST", "/sync" + query({ force: force || undefined })),

  reviewDays: () => request("GET", "/reviews"),
  review: (day) => request("GET", "/reviews/" + (day || "latest")),
  journal: (day) => request("GET", "/journal/" + day),
  saveJournal: (day, content) => request("PUT", "/journal/" + day, { content }),
  indexBars: (symbol, limit = 180) => request("GET", `/indices/${symbol}/bars` + query({ limit })),

  news: (params) => request("GET", "/news" + query(params)),
  newsTags: () => request("GET", "/news/tags"),
  refreshNews: () => request("POST", "/news/refresh"),

  outlook: (day) => request("GET", "/outlook" + query({ day })),
  trackRecord: () => request("GET", "/outlook/track-record"),

  watchlist: () => request("GET", "/watchlist"),
  addWatch: (symbol, note = "") => request("POST", "/watchlist", { symbol, note }),
  noteWatch: (symbol, note) => request("PATCH", "/watchlist/" + symbol, { note }),
  removeWatch: (symbol) => request("DELETE", "/watchlist/" + symbol),
  searchStocks: (q) => request("GET", "/stocks/search" + query({ q })),
  stock: (symbol) => request("GET", "/stocks/" + symbol),
};
