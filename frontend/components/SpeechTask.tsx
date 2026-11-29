"use client";

import {useCallback, useEffect, useRef, useState} from "react";
import {transcribeLocalClip} from "@/lib/api";
import {useI18n} from "@/lib/i18n";

type Capture = {
  stream?: MediaStream;
  context?: AudioContext;
  recorder?: AudioWorkletNode;
  timer?: ReturnType<typeof setTimeout>;
  parts: Int16Array[];
  samples: number;
};
type Status = "idle" | "requesting" | "recording" | "processing";

function release(c: Capture) {
  clearTimeout(c.timer);
  if (c.recorder) {
    c.recorder.port.onmessage = null;
    c.recorder.disconnect();
  }
  c.stream?.getTracks().forEach(track => track.stop());
  if (c.context && c.context.state !== "closed") void c.context.close();
}

export default function SpeechTask({aliases, disabled, onConfirm}: {
  aliases: Record<string,string>; disabled: boolean;
  onConfirm: (transcript: string, task: string, id: string) => void;
}) {
  const {t} = useI18n();
  const active = useRef<Capture | null>(null);
  const request = useRef<AbortController | null>(null);
  const confirmation = useRef<string | null>(null);
  const [status,setStatus] = useState<Status>("idle");
  const [text,setText] = useState("");
  const [error,setError] = useState("");
  const normalized = text.trim().replace(/[。.!！?？]+$/u,"").trim();
  const match = Object.hasOwn(aliases, normalized) ? aliases[normalized] : "";

  const cancel = useCallback(() => {
    if (active.current) release(active.current);
    active.current = null;
    request.current?.abort();
    request.current = null;
    confirmation.current = null;
    setText("");
    setError("");
    setStatus("idle");
  }, []);

  useEffect(() => {
    window.addEventListener("blur", cancel);
    return () => { window.removeEventListener("blur", cancel); cancel(); };
  }, [cancel]);
  useEffect(() => { if (disabled) cancel(); }, [disabled, cancel]);

  async function finish() {
    const c = active.current;
    if (!c) return;
    active.current = null;
    release(c);
    if (!c.samples) { setStatus("idle"); return; }
    const data = new Int16Array(c.samples);
    let offset = 0;
    for (const part of c.parts) { data.set(part,offset); offset += part.length; }
    const controller = new AbortController();
    request.current = controller;
    setStatus("processing");
    try {
      const transcript = await transcribeLocalClip(data.buffer, controller.signal);
      if (!controller.signal.aborted) {
        confirmation.current = crypto.randomUUID();
        setText(transcript);
        if (!transcript) setError(t("No speech recognized"));
      }
    } catch (e) {
      if (!controller.signal.aborted) setError(String(e));
    } finally {
      if (request.current === controller) { request.current = null; setStatus("idle"); }
    }
  }

  async function begin() {
    if (disabled || active.current || request.current) return;
    const c: Capture = {parts: [], samples: 0};
    active.current = c;
    confirmation.current = null;
    setText(""); setError(""); setStatus("requesting");
    try {
      const stream = await navigator.mediaDevices.getUserMedia({audio: {channelCount:1}});
      if (active.current !== c) { stream.getTracks().forEach(track => track.stop()); return; }
      c.stream = stream;
      const context = new AudioContext({sampleRate:16000});
      c.context = context;
      await context.audioWorklet.addModule("/operator-voice-pcm.js");
      if (active.current !== c) return;
      await context.resume();
      if (active.current !== c) return;
      const recorder = new AudioWorkletNode(context, "operator-voice-pcm", {numberOfOutputs:0});
      c.recorder = recorder;
      recorder.port.onmessage = ({data}: MessageEvent<Int16Array>) => {
        if (active.current !== c) return;
        const part = data.subarray(0,160000 - c.samples);
        c.parts.push(part); c.samples += part.length;
        if (c.samples >= 160000) void finish();
      };
      context.createMediaStreamSource(stream).connect(recorder);
      c.timer = setTimeout(() => void finish(), 10000);
      setStatus("recording");
    } catch (e) {
      if (active.current === c) { cancel(); setError(String(e)); }
    }
  }
  return <div className="mt-3 space-y-2 text-xs">
    <button type="button" className="nerv-control action touch-none"
      disabled={disabled || status === "processing"}
      onPointerDown={e => { if (e.button === 0) { e.currentTarget.setPointerCapture(e.pointerId); void begin(); } }}
      onPointerUp={() => void finish()} onPointerCancel={cancel}
      onKeyDown={e => { if ((e.key === " " || e.key === "Enter") && !e.repeat) { e.preventDefault(); void begin(); } }}
      onKeyUp={e => { if (e.key === " " || e.key === "Enter") { e.preventDefault(); void finish(); } }}>
      {status === "recording" ? t("Release to transcribe") : t("Hold to speak")}
    </button>
    <span role="status">{status === "processing" ? t("Transcribing locally") : status === "requesting" ? t("Opening microphone") : ""}</span>
    {text && <div>{t("Recognized speech")}: {text}<br/>{t("Policy instruction")}: {match || t("No matching instruction")}</div>}
    {error && <p role="alert">{error}</p>}
    {match && <button type="button" className="nerv-control action" disabled={disabled} onClick={() => {
      const id = confirmation.current;
      if (!id) return;
      confirmation.current = null;
      setText("");
      onConfirm(text,match,id);
    }}>{t("Confirm voice instruction")}</button>}
    {(text || status !== "idle") && <button type="button" className="nerv-control" onClick={cancel}>{t("Cancel")}</button>}
  </div>;
}
