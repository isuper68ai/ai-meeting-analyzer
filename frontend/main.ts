import "./style.css";

type Meeting = {
  id: string;
  title: string;
  filename: string;
  created: number;
  status: string;
  stage: string;
  audio_status: string;
  warning: string | null;
  error: string | null;
  retryable: number;
};
type Evidence = { text: string };
type Summary = {
  overview: Evidence[];
  participants: Evidence[];
  topics: Evidence[];
  decisions: Evidence[];
  tasks: { action: string; assignee: string | null; deadline: string | null }[];
  questions: Evidence[];
};
type Details = Meeting & {
  duration: number | null;
  transcript: { language?: string; segments: { ru?: string; en?: string; speaker: string; start: number; end: number; text: string }[] } | null;
  summary: Summary | null;
  costs: { transcribing: number; analyzing: number };
  estimated: boolean;
  reserved: boolean;
};
type History = {
  meetings: Meeting[];
  budget: { spent: number; reserved: number; remaining: number; limit: number; estimated: number };
};
type Upload = { id: string; url: string; cloud: boolean; duplicate?: boolean };

const stages: Record<string, string> = {
  uploading: "Передача файла", extracting: "Извлечение аудио", transcribing: "Распознавание речи",
  analyzing: "Анализ расшифровки", saving: "Сохранение", ready: "Готов", error: "Ошибка",
};
const statuses: Record<string, string> = {
  uploading: "Обрабатывается", processing: "Обрабатывается", ready: "Готов", error: "Ошибка",
};

function $<T extends HTMLElement = HTMLElement>(id: string): T {
  return document.getElementById(id) as T;
}

function node<K extends keyof HTMLElementTagNameMap>(tag: K, value = "", className = "") {
  const element = document.createElement(tag);
  element.textContent = value;
  if (className) element.className = className;
  return element;
}

function button(text: string, handler: () => void, className = "") {
  const element = node("button", text, className);
  element.type = "button";
  element.addEventListener("click", handler);
  return element;
}

class APIError extends Error {
  constructor(readonly status: number, message: string) { super(message); }
}

async function api<T>(path: string, method = "GET", data?: object): Promise<T> {
  const response = await fetch(path, {
    method,
    headers: data ? { "Content-Type": "application/json" } : undefined,
    body: data ? JSON.stringify(data) : undefined,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new APIError(response.status, typeof body.detail === "string" ? body.detail : "Запрос не выполнен.");
  }
  return response.json();
}

function message(error: unknown) {
  return error instanceof Error ? error.message : "Произошла ошибка.";
}

const date = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "medium", timeStyle: "short", timeZone: "Europe/Moscow",
});
const money = (micro: number) => {
  const usd = new Intl.NumberFormat("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 6 });
  const rub = new Intl.NumberFormat("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 4 });
  return `$${usd.format(micro / 1e6)} · ${rub.format(micro / 1e4)} ₽`;
};
const time = (seconds: number) =>
  `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;

let loggedIn = false;
let selected = "";
let currentJob = "";
let cloudJob = "";
let language: "ru" | "en" = "ru";
let browserAudio = false;
function progress(stage: string, failed = false) {
  const steps = [
    ["idle", "Ожидание"], ["checking", "Проверка"],
    ...(browserAudio ? [["browser", "Извлечение аудио"]] : []),
    ["uploading", "Загрузка"], ["extracting", browserAudio ? "Проверка аудио" : "Извлечение аудио"],
    ["transcribing", "Распознавание"], ["analyzing", "Анализ"], ["saving", "Сохранение"], ["ready", "Готов"],
  ];
  const index = Math.max(0, steps.findIndex(([key]) => key === stage));
  const bar = $<HTMLProgressElement>("progress");
  bar.max = steps.length - 1;
  bar.value = index;
  bar.classList.toggle("failed", failed);
  bar.setAttribute("aria-valuetext", (failed ? "Ошибка · " : "") + steps[index][1]);
  $("steps").replaceChildren(...steps.map(([, label], i) => {
    const item = node("span", label, i < index ? "done" : "");
    if (i === index) {
      item.className = failed ? "failed" : "current";
      item.setAttribute("aria-current", "step");
    }
    return item;
  }));
}

let busy = false;
let active = false;
let uploading = "";
let uploadNote = "";
let selectedSnapshot = "";
let playerKey = "";
let requestVersion = 0;
let tab: "summary" | "transcript" = "summary";

function setSession(visible: boolean) {
  loggedIn = visible;
  $("login").hidden = visible;
  $("workspace").hidden = !visible;
  $("logout").hidden = !visible;
  if (!visible) {
    $("cloud-status").replaceChildren();
    $<HTMLInputElement>("cloud-url").value = "";
    currentJob = cloudJob = "";
    selected = "";
    selectedSnapshot = "";
    playerKey = "";
    $("player").replaceChildren();
    $("detail").replaceChildren();
    $("meetings").replaceChildren();
  }
}

function setUploadControls() {
  $<HTMLButtonElement>("import-button").disabled = busy || active;
  $<HTMLInputElement>("cloud-url").disabled = busy || active;
  $<HTMLButtonElement>("file-button").disabled = busy || active;
  $<HTMLInputElement>("file").disabled = busy || active;
  $<HTMLFieldSetElement>("mode").disabled = busy || active;
  $<HTMLButtonElement>("logout").disabled = busy;
}

function updateHistory(data: History) {
  active = data.meetings.some(({ status }) => status === "processing" || status === "uploading");
  setUploadControls();
  const transfer = data.meetings.find(({ status }) => status === "uploading");
  const processing = data.meetings.find(({ status }) => status === "processing");
  $("cancel-upload").hidden = busy || !transfer;
  $("cancel-upload").dataset.id = transfer?.id;
  $("spent").textContent = money(data.budget.spent);
  $("remaining").textContent = `Остаток ${money(data.budget.remaining)}`;
  $("reserve").textContent = data.budget.reserved ? `Резерв ${money(data.budget.reserved)}`
    : data.budget.estimated ? "Расходы рассчитаны по данным API" : "";
  $("meter-fill").style.width = `${Math.min(100, 100 * (1 - data.budget.remaining / data.budget.limit))}%`;
  if (!busy) {
    const job = processing ?? transfer ?? data.meetings.find(m => m.id === currentJob);
    if (job && currentJob !== job.id) {
      currentJob = job.id;
      browserAudio = false;
    }
    if (job && job.id === cloudJob) {
      if (job.status === "ready") $("cloud-status").textContent = "Готов";
      else if (job.status === "error") {
        $("cloud-status").textContent = job.error;
        if (job.stage === "extracting") offerFile();
      } else $("cloud-status").textContent = stages[job.stage];
    }
    progress(job?.stage ?? "idle", job?.status === "error");
    $("upload-status").textContent = processing
      ? `Обрабатывается · ${stages[processing.stage]}${uploadNote ? ` · ${uploadNote}` : ""}`
      : transfer ? "Передача не подтверждена. Можно отменить незавершённую загрузку."
        : job?.status === "ready" ? "Готово" : job?.status === "error" ? "Ошибка обработки" : "Ожидание файла";
    if (!processing) uploadNote = "";
  }

  if (!selected) selected = data.meetings[0]?.id ?? "";
  const items = data.meetings.map((meeting) => {
    const item = button("", () => select(meeting.id), "meeting");
    item.setAttribute("aria-current", String(meeting.id === selected));
    item.append(node("strong", meeting.title), node("span", meeting.filename, "filename"),
      node("small", `${date.format(meeting.created * 1000)} · ${statuses[meeting.status]}`));
    return item;
  });
  $("meetings").replaceChildren(...items.length ? items : [node("p", "Встречи не найдены.", "muted")]);
}

async function refresh() {
  const version = ++requestVersion;
  try {
    const data = await api<History>(`/api/meetings?q=${encodeURIComponent($<HTMLInputElement>("search").value)}`);
    if (version !== requestVersion) return;
    setSession(true);
    updateHistory(data);
    $("app-error").textContent = "";
    if (selected) {
      const details = await api<Details>(`/api/meetings/${selected}`);
      if (version !== requestVersion) return;
      renderDetail(details);
    } else {
      $("detail").replaceChildren(node("p", "После обработки запись появится в истории.", "muted"));
    }
  } catch (error) {
    if (version !== requestVersion) return;
    if (error instanceof APIError && error.status === 401) setSession(false);
    else if (error instanceof APIError && error.status === 404 && selected) {
      selected = "";
      $("player").replaceChildren();
      void refresh();
    } else {
      $("app-error").textContent = message(error);
    }
  }
}

function select(id: string) {
  if (id !== selected) {
    $("player").replaceChildren();
    playerKey = "";
    selectedSnapshot = "";
    language = "ru";
    tab = "summary";
  }
  selected = id;
  void refresh();
}

function sections(summary: Summary): [string, string[]][] {
  return [
    ["Краткое содержание", summary.overview.map(({ text }) => text)],
    ["Участники", summary.participants.map(({ text }) => text)],
    ["Основные темы", summary.topics.map(({ text }) => text)],
    ["Принятые решения", summary.decisions.map(({ text }) => text)],
    ["Задачи", summary.tasks.map(({ action, assignee, deadline }) =>
      `${action} · Ответственный: ${assignee ?? "Не указан"} · Срок: ${deadline ?? "Не указан"}`)],
    ["Открытые вопросы", summary.questions.map(({ text }) => text)],
  ];
}

function renderDetail(meeting: Details) {
  const snapshot = JSON.stringify([meeting, tab, language]);
  if (snapshot === selectedSnapshot) return;
  selectedSnapshot = snapshot;
  const content = $("detail");
  const header = node("div", "", "detail-header");
  const title = node("div");
  title.append(node("h2", meeting.title),
    node("p", `${meeting.filename} · ${date.format(meeting.created * 1000)}`, "muted"));
  header.append(title, node("span", statuses[meeting.status], `status ${meeting.status}`));
  content.replaceChildren(header);
  if (meeting.status === "uploading" || meeting.status === "processing") {
    content.append(node("p", stages[meeting.stage], "muted"));
  }
  if (meeting.error) {
    content.append(node("p", meeting.error, "error"));
    if (meeting.stage === "extracting") {
      content.append(button("Загрузить файл с компьютера", () => $<HTMLInputElement>("file").click(), "text-button"));
    }
  }
  if (meeting.warning) content.append(node("p", meeting.warning, "warning"));
  if (meeting.estimated) {
    const { transcribing, analyzing } = meeting.costs;
    content.append(node("p",
      `Распознавание ${money(transcribing)} · Анализ ${money(analyzing)} · Итого ${money(transcribing + analyzing)}. `
      + (meeting.reserved ? "С учётом резерва." : "Расчёт по данным API."), "costs"));
  }
  const actions = node("div", "", "actions");
  if (meeting.retryable) actions.append(button("Повторить", () => void runAction(
    () => api(`/api/meetings/${meeting.id}/retry`, "POST"))));
  if (meeting.status === "ready") {
    if (meeting.transcript?.segments.length) actions.append(button("Повторить анализ", () => {
      if (!window.confirm("Обновить имена в расшифровке и пересобрать конспект? Будет оплачен только анализ текста через OpenAI.")) return;
      currentJob = meeting.id;
      void runAction(() => api(`/api/meetings/${meeting.id}/retry?reanalyze=true`, "POST"));
    }));
    actions.append(button("Переименовать", () => {
      const value = window.prompt("Название встречи", meeting.title);
      if (value?.trim()) void runAction(() => api(`/api/meetings/${meeting.id}`, "PATCH", { title: value.trim() }));
    }));
  }
  if (meeting.summary) actions.append(button("Копировать конспект", () => {
    const text = sections(meeting.summary!).map(([title, entries]) =>
      `${title}\n${entries.length ? entries.map((entry) => `• ${entry}`).join("\n") : "Нет"}`).join("\n\n");
    void navigator.clipboard.writeText(text).then(() => {
      $("app-error").textContent = "Конспект скопирован.";
    }).catch(() => { $("app-error").textContent = "Не удалось скопировать конспект."; });
  }));
  if (meeting.status === "ready" || meeting.status === "error") actions.append(button("Удалить", () => {
    if (window.confirm("Удалить встречу и её материалы?")) void runAction(async () => {
      await api(`/api/meetings/${meeting.id}`, "DELETE");
      selected = "";
      playerKey = "";
      $("player").replaceChildren();
    });
  }, "danger"));
  if (actions.children.length) content.append(actions);
  if (meeting.transcript || meeting.summary) {
    const tabs = node("nav", "", "tabs");
    for (const [mode, label] of [["summary", "Конспект"], ["transcript", "Расшифровка"]] as const) {
      const toggle = button(label, () => { tab = mode; renderDetail(meeting); }, mode === tab ? "chosen" : "");
      toggle.setAttribute("aria-pressed", String(mode === tab));
      tabs.append(toggle);
    }
    content.append(tabs);
    if (tab === "summary") {
      if (!meeting.summary) content.append(node("p", "Конспект недоступен.", "muted"));
      else for (const [title, entries] of sections(meeting.summary)) {
        content.append(node("h3", title));
        if (!entries.length) content.append(node("p", "Нет.", "muted"));
        else {
          const list = node("ul");
          list.append(...entries.map((entry) => node("li", entry)));
          content.append(list);
        }
      }
    } else {
      const segments = meeting.transcript?.segments ?? [];
      const bilingual = segments.length > 0 && segments.every(s => s.en && s.ru);
      if (bilingual) {
        const languages = node("div", "", "tabs");
        for (const [key, label] of [["ru", "Русский"], ["en", "English"]] as const) {
          const choice = button(label, () => { language = key; renderDetail(meeting); },
            language === key ? "chosen" : "");
          choice.setAttribute("aria-pressed", String(language === key));
          languages.append(choice);
        }
        content.append(languages);
      }
      for (const segment of segments) {
      const row = node("div", "", "segment");
      row.append(node("span", `${time(segment.start)}–${time(segment.end)}`, "timestamp"),
        node("strong", segment.speaker), node("p", bilingual ? segment[language]! : segment.text));
      content.append(row);
      }
    }
  }
  renderPlayer(meeting);
}

function renderPlayer(meeting: Details) {
  const key = `${meeting.id}/${meeting.audio_status}`;
  if (key === playerKey) return;
  playerKey = key;
  const player = $("player");
  player.replaceChildren();
  if (meeting.audio_status === "available") {
    const label = node("h3", "Аудиозапись");
    const load = button("Открыть аудиозапись", () => void runAction(async () => {
      const { url } = await api<{ url: string }>(`/api/meetings/${meeting.id}/audio`);
      if (playerKey !== key) return;
      const audio = node("audio");
      audio.controls = true;
      audio.preload = "metadata";
      audio.src = url;
      audio.addEventListener("error", () => {
        if (playerKey === key) player.replaceChildren(label, node("p", "Аудио недоступно. Запросите новую ссылку.", "muted"), load);
      });
      player.replaceChildren(label, audio);
    }, false));
    player.append(label, load);
  } else if (meeting.status === "ready" || meeting.status === "error") {
    player.append(node("p", meeting.audio_status === "evicted" ? "Аудиозапись удалена для освобождения места."
      : "Аудиозапись недоступна на этом этапе.", "muted"));
  }
}

async function runAction(action: () => Promise<unknown>, reload = true) {
  try {
    await action();
    if (reload) await refresh();
  } catch (error) {
    $("app-error").textContent = message(error);
  }
}

function offerFile() {
  $("cloud-status").append(" ", button("Загрузить файл с компьютера", () => $<HTMLInputElement>("file").click(), "text-button"));
}

$("cloud-import").addEventListener("submit", async event => {
  event.preventDefault();
  if (busy || active) return;
  const input = $<HTMLInputElement>("cloud-url");
  busy = true;
  browserAudio = false;
  currentJob = cloudJob = uploadNote = "";
  $("upload-error").textContent = "";
  setUploadControls();
  progress("checking");
  $("upload-status").textContent = "Проверка ссылки и скачивание. Не закрывайте страницу.";
  $("cloud-status").textContent = "Скачивание из облака…";
  try {
    const task = await api<{ id: string; duplicate?: boolean }>("/api/import", "POST", { url: input.value.trim() });
    input.value = "";
    $<HTMLInputElement>("search").value = "";
    currentJob = cloudJob = task.id;
    progress(task.duplicate ? "ready" : "extracting");
    $("cloud-status").textContent = task.duplicate ? "Готов" : "Видео получено. Страницу можно закрыть.";
    select(task.id);
  } catch (error) {
    $("cloud-status").textContent = error instanceof APIError ? error.message : "Связь прервана. Проверьте историю встреч.";
    offerFile();
  } finally {
    busy = false;
    setUploadControls();
    void refresh();
  }
});

async function submitFile(file: File) {
  if (busy || active) return;
  busy = true;
  currentJob = cloudJob = "";
  $("cloud-status").replaceChildren();
  browserAudio = false;
  progress("checking");
  setUploadControls();
  $("upload-error").textContent = "";
  $("upload-status").textContent = "Проверка файла. Не закрывайте страницу.";
  uploadNote = "";
  try {
    if (!/\.(mp4|webm)$/i.test(file.name)) throw new Error("Выберите видео MP4 или WebM.");
    if (!file.size || file.size > 50_000_000) throw new Error("Размер записи должен быть больше нуля и не более 50 МБ.");
    const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", await file.arrayBuffer()));
    const digest = Array.from(hash, (byte) => byte.toString(16).padStart(2, "0")).join("");
    const existing = await api<{ id: string } | null>(`/api/duplicate/${digest}`);
    if (existing) { currentJob = existing.id; $<HTMLInputElement>("search").value = ""; select(existing.id); return; }
    const mode = document.querySelector<HTMLInputElement>("input[name=mode]:checked")?.value;
    let source: Blob = file;
    let kind = "video";
    if (mode !== "server") {
      browserAudio = true;
      progress("browser");
      $("upload-status").textContent = "Извлечение аудио в браузере. Не закрывайте страницу.";
      const engine = await import("./extract").catch(() => null);
      try {
        if (!engine) throw new Error("Модуль извлечения аудио не загрузился.");
        source = await engine.extract(file);
        kind = "audio";
      } catch (error) {
        if (mode === "browser" || (engine && error instanceof engine.InvalidVideo)) throw error;
        browserAudio = false;
        uploadNote = "Извлечение переключено на сервер";
      }
    }
    progress("uploading");
    $("upload-status").textContent = [uploadNote, "Передача файла. Не закрывайте страницу."].filter(Boolean).join(" · ");
    const task = await api<Upload>("/api/uploads", "POST", {
      filename: file.name, digest, video_bytes: file.size, source_bytes: source.size, kind,
    });
    if (task.duplicate) { currentJob = task.id; browserAudio = false; select(task.id); return; }
    currentJob = task.id;
    uploading = task.id;
    let body: Blob | FormData = source;
    if (task.cloud) {
      const form = new FormData();
      form.append("cacheControl", "0");
      form.append("", source, kind === "audio" ? "audio.mp3" : file.name);
      body = form;
    }
    const upload = await fetch(task.url, { method: "PUT", body, credentials: task.cloud ? "omit" : "same-origin" });
    if (!upload.ok) throw new Error("Передача файла прервана. Попробуйте ещё раз.");
    await api(`/api/uploads/${task.id}/complete`, "POST");
    uploading = "";
    progress("extracting");
    $("upload-status").textContent = "Файл принят. Страницу можно закрыть.";
    select(task.id);
  } catch (error) {
    progress("idle", true);
    $("upload-error").textContent = `Ошибка · ${message(error)}`;
    if (uploading) {
      await api(`/api/uploads/${uploading}`, "DELETE").catch(() => {});
      uploading = "";
    }
  } finally {
    busy = false;
    setUploadControls();
    void refresh();
  }
}

$("login-form").addEventListener("submit", (event) => {
  event.preventDefault();
  $("login-error").textContent = "";
  const input = $<HTMLInputElement>("code");
  void api("/api/login", "POST", { code: input.value }).then(() => {
    input.value = "";
    return refresh();
  }).catch((error) => { $("login-error").textContent = message(error); });
});
$("logout").addEventListener("click", () => void runAction(async () => {
  await api("/api/logout", "POST");
  ++requestVersion;
  setSession(false);
}, false));
$("cancel-upload").addEventListener("click", () => void runAction(async () => {
  const id = $("cancel-upload").dataset.id;
  if (id) await api(`/api/uploads/${id}`, "DELETE");
}));
$("file-button").addEventListener("click", () => $<HTMLInputElement>("file").click());
const fileInput = $<HTMLInputElement>("file");
fileInput.addEventListener("change", () => {
  if (fileInput.files?.[0]) void submitFile(fileInput.files[0]);
  fileInput.value = "";
});
const drop = $("drop");
drop.addEventListener("dragover", (event) => { event.preventDefault(); drop.classList.add("drag"); });
drop.addEventListener("dragleave", () => drop.classList.remove("drag"));
drop.addEventListener("drop", (event) => {
  event.preventDefault();
  drop.classList.remove("drag");
  const files = event.dataTransfer?.files;
  if (files?.length === 1) void submitFile(files[0]);
  else $("upload-error").textContent = "Выберите один видеофайл.";
});
let searchTimer: number;
$("search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = window.setTimeout(() => void refresh(), 250);
});
window.addEventListener("beforeunload", (event) => {
  if (busy) event.preventDefault();
});
window.setInterval(() => { if (loggedIn && active && !busy && !document.hidden) void refresh(); }, 5000);
document.addEventListener("visibilitychange", () => {
  if (loggedIn && !busy && !document.hidden) void refresh();
});
void refresh();

