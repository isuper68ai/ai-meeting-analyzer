import { FFmpeg } from "@ffmpeg/ffmpeg";
import coreURL from "@ffmpeg/core?url";
import wasmURL from "@ffmpeg/core/wasm?url";

export class InvalidVideo extends Error {}

export async function extract(file: File): Promise<Blob> {
  const ffmpeg = new FFmpeg();
  const input = file.name.toLowerCase().endsWith(".webm") ? "input.webm" : "input.mp4";
  const bytes = new Uint8Array(await file.arrayBuffer());
  const header = new TextDecoder("latin1").decode(bytes.subarray(0, 4096));
  const expectedHeader = input.endsWith(".mp4")
    ? header.slice(4, 8) === "ftyp"
    : bytes[0] === 0x1a && bytes[1] === 0x45 && bytes[2] === 0xdf && bytes[3] === 0xa3
      && header.includes("webm");
  if (!expectedHeader) throw new InvalidVideo("Содержимое файла не соответствует формату MP4 или WebM.");
  try {
    const startup = new AbortController();
    const timer = window.setTimeout(() => startup.abort(), 45000);
    try {
      await ffmpeg.load({ coreURL, wasmURL }, { signal: startup.signal });
    } finally {
      window.clearTimeout(timer);
    }
    await ffmpeg.writeFile(input, bytes);
    await ffmpeg.ffprobe(["-v", "error", "-show_format", "-show_streams",
      "-of", "json", input, "-o", "metadata.json"], 30000);
    const metadata = await ffmpeg.readFile("metadata.json", "utf8")
      .then((result) => JSON.parse(String(result)))
      .catch(() => { throw new Error("Браузеру не удалось проверить видео."); });
    const streams = metadata.streams ?? [];
    if (!streams.some((stream: { codec_type: string; disposition?: { attached_pic?: number } }) =>
      stream.codec_type === "video" && !stream.disposition?.attached_pic)) {
      throw new InvalidVideo("В файле нет видеодорожки.");
    }
    if (!streams.some((stream: { codec_type: string }) => stream.codec_type === "audio")) {
      throw new InvalidVideo("В файле нет аудиодорожки.");
    }
    const duration = Number(metadata.format?.duration);
    if (!Number.isFinite(duration) || duration <= 0) throw new Error("Браузер не смог определить длительность.");
    if (duration > 300) throw new InvalidVideo("Длительность записи превышает 5 минут.");
    const status = await ffmpeg.exec(["-i", input, "-map", "0:a:0", "-vn",
      "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "64k", "audio.mp3"], 60000);
    if (status !== 0) throw new Error("Браузеру не удалось извлечь аудио.");
    const audio = await ffmpeg.readFile("audio.mp3");
    if (typeof audio === "string" || !audio.byteLength || audio.byteLength > 3_000_000) {
      throw new Error("Браузер вернул аудиодорожку недопустимого размера.");
    }
    return new Blob([new Uint8Array(audio)], { type: "audio/mpeg" });
  } finally {
    ffmpeg.terminate();
  }
}
