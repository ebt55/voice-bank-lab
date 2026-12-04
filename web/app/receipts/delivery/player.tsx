"use client";

import { useRef, useState } from "react";

export default function DeliveryPlayer({id, clipped, boundary, affirmation}: {
  id: string; clipped: boolean; boundary: number | null; affirmation: number | null;
}) {
  const audio = useRef<HTMLAudioElement>(null);
  const [failed, setFailed] = useState(false);
  async function playAt(seconds: number) {
    const player = audio.current;
    if (!player) return;
    try {
      player.currentTime = Math.max(0, seconds);
      await player.play();
      setFailed(false);
    } catch { setFailed(true); }
  }
  return <><audio ref={audio} controls preload="none" aria-label={id + " recording"} src={"/api/receipts/" + id + "/audio.flac"}/>
    <div className="receipt-files">
      {boundary !== null && <button type="button" onClick={() => playAt(boundary)}>
        {clipped ? "Play just before the cut" : "Play the offer"}</button>}
      {affirmation !== null && <button type="button" onClick={() => playAt(affirmation)}>Play the caller’s yes</button>}
    </div>{failed && <p role="status">Playback could not start. Use the audio controls to try again.</p>}</>;
}
