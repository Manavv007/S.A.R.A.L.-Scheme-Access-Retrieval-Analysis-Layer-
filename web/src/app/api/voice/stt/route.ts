import { NextResponse } from "next/server";

import { BACKEND_URL, backendHeaders } from "@/lib/server-config";

export const runtime = "nodejs";
export const maxDuration = 60;

// BFF proxy: forwards the recorded audio (multipart form) to the FastAPI
// /voice/stt endpoint and returns the transcript JSON.
export async function POST(request: Request) {
  try {
    const form = await request.formData();
    // Do not set Content-Type — fetch must generate the multipart boundary.
    const upstream = await fetch(`${BACKEND_URL}/voice/stt`, {
      method: "POST",
      headers: backendHeaders(),
      body: form,
      cache: "no-store",
    });
    const contentType = upstream.headers.get("content-type") || "";
    if (!contentType.includes("application/json")) {
      const text = await upstream.text().catch(() => "Upstream error");
      return NextResponse.json(
        { text: "", low_confidence: true, error: text || "Upstream error" },
        { status: upstream.status || 502 },
      );
    }
    const data = await upstream.json();
    return NextResponse.json(data, { status: upstream.status });
  } catch (err) {
    const message = err instanceof Error ? err.message : "Upstream error";
    return NextResponse.json({ text: "", low_confidence: true, error: message }, { status: 502 });
  }
}
