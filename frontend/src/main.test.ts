import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const VIDEO_URL = "https://www.youtube.com/watch?v=abc123";
const PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLtest";
const VIDEO = {
  video_id: "abc123",
  title: "One & Only",
  thumbnail: "",
  duration: 60,
  uploader: "Tester",
  formats: [],
};
const PLAYLIST = {
  playlist_id: "PLtest",
  title: "Test Playlist",
  uploader: "Tester",
  video_count: 2,
  entries: [
    { video_id: "first", title: "First", duration: 60, thumbnail: "" },
    { video_id: "second", title: "Second", duration: 60, thumbnail: "" },
  ],
};

function find<T extends Element>(selector: string): T {
  const element = document.querySelector<T>(selector);
  if (!element) throw new Error(`${selector} is not on the page`);
  return element;
}

async function submit(url: string, status: number, body: unknown): Promise<void> {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify(body), { status })),
  );
  const input = find<HTMLInputElement>("#url-input");
  input.value = url;
  input.dispatchEvent(new Event("input"));
  find("#url-form").dispatchEvent(new Event("submit", { cancelable: true }));
  await vi.waitFor(() => expect(input.disabled).toBe(false));
}

function choose(selector: string, value: string): void {
  const select = find<HTMLSelectElement>(selector);
  select.value = value;
  select.dispatchEvent(new Event("change"));
}

function requestedDownload(open: ReturnType<typeof vi.fn>): Record<string, string> {
  expect(open).toHaveBeenCalledTimes(1);
  const { pathname, searchParams } = new URL(open.mock.calls[0][0], location.origin);
  expect(pathname).toBe("/api/download");
  return Object.fromEntries(searchParams);
}

describe("the page", () => {
  const open = vi.fn();

  beforeEach(async () => {
    vi.resetModules();
    open.mockReset();
    vi.stubGlobal("open", open);
    document.body.innerHTML = '<div id="app"></div>';
    await import("./main");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("downloads a video in the quality chosen on the page", async () => {
    await submit(VIDEO_URL, 200, VIDEO);
    choose("#quality-select", "720");
    find<HTMLButtonElement>("#download-btn").click();

    expect(requestedDownload(open)).toEqual({
      url: VIDEO_URL,
      fmt: "mp4",
      quality: "720",
      title: "One & Only",
    });
  });

  it("downloads the clicked playlist entry in the format chosen on the page", async () => {
    await submit(PLAYLIST_URL, 200, PLAYLIST);
    choose("#format-select", "mp3");
    find<HTMLButtonElement>("li:nth-child(2) button").click();

    expect(requestedDownload(open)).toEqual({
      url: "https://www.youtube.com/watch?v=second",
      fmt: "mp3",
      quality: "best",
      title: "Second",
    });
  });

  it("names the playlist, then offers the format, then lists up to 200 videos", async () => {
    await submit(PLAYLIST_URL, 200, PLAYLIST);

    const order = [...document.querySelectorAll("h2, #format-select, li")].map(
      (element) => element.tagName,
    );
    expect(order).toEqual(["H2", "SELECT", "LI", "LI"]);
  });

  it("shows an error as text and clears the previous result", async () => {
    await submit(VIDEO_URL, 200, VIDEO);
    const message = 'Nope <img src="x" onerror="alert(1)">';
    await submit(VIDEO_URL, 400, { error: { code: "invalid_url", message } });

    expect(find("#error-section").textContent?.trim()).toBe(message);
    expect(document.querySelector("#app img")).toBeNull();
    expect(document.querySelector("#download-btn")).toBeNull();
  });
});
