import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ImagePlus, Sparkles, Upload } from "lucide-react";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { createPortal } from "react-dom";

import { drawings, type Settings, type TrackActions, type TrackRecord } from "../api";
import { DRAWING_POLL_MS, drawingFinished, drawingStage } from "../drawings";
import { focusOnMount } from "../focus";
import { messageOf, readableName } from "../lib";
import { Dialog } from "./Dialog";
import { useToast } from "./Toasts";

/** Fit a chosen picture to the cover's 3:2 shape, as a JPEG data URL. */
export async function fittedCover(file: File, [width, height]: [number, number], quality = 0.9): Promise<string> {
  let bitmap: ImageBitmap;
  try {
    bitmap = await createImageBitmap(file);
  } catch {
    throw new Error("Choose a valid JPG, PNG, or WebP picture.");
  }
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const context = canvas.getContext("2d")!;
  const scale = Math.max(width / bitmap.width, height / bitmap.height);
  const [drawnWidth, drawnHeight] = [bitmap.width * scale, bitmap.height * scale];
  context.drawImage(bitmap, (width - drawnWidth) / 2, (height - drawnHeight) / 2, drawnWidth, drawnHeight);
  bitmap.close();
  return canvas.toDataURL("image/jpeg", quality);
}

/** Whether a track still shows the placeholder, or nothing, instead of its own cover art. */
export const needsCover = (track: TrackRecord) => track.cover === "placeholder" || track.cover === "none";

type Props = { track: TrackRecord; actions: TrackActions; settings: Settings; className: string; label?: string };

/**
 * Add a track's cover: upload a picture, or have Luna Sentia's image model draw one on this machine (it shows the
 * song's title). Either is stored in Luna Visia, then shown on the track.
 */
export function AddCover({ track, actions, settings, className, label }: Props) {
  const toast = useToast();
  const client = useQueryClient();
  const input = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [choosing, setChoosing] = useState(false);
  const [drawing, setDrawing] = useState<{ id: string; status: string } | null>(null);
  const availability = useQuery({ queryKey: ["cover-drawing-availability"], queryFn: drawings.availability, enabled: choosing, staleTime: 30_000 });
  const name = readableName(track.name);

  const store = async (file: File | undefined) => {
    if (!file) return;
    setBusy(true);
    toast(`Storing the cover of ${name} in Luna Visia…`);
    try {
      const dataUrl = await fittedCover(file, settings.cover_upload_size);
      await actions.storeCover.mutateAsync({ name: track.name, dataUrl });
      toast(`${name} has its new cover, saved in Luna Visia`);
    } catch (failure) {
      toast(messageOf(failure, `The cover of ${name} could not be stored in Luna Visia.`));
    } finally {
      setBusy(false);
    }
  };

  const draw = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const details = String(new FormData(event.currentTarget).get("details") ?? "").trim();
    setChoosing(false);
    try {
      const started = await drawings.start(track.name, details);
      setDrawing({ id: started.id, status: started.status });
      toast(`Luna's image model is drawing the cover of ${name}; it takes a few minutes and you can keep listening`);
    } catch (failure) {
      toast(messageOf(failure, `The cover of ${name} could not be drawn.`));
    }
  };

  // Follow the drawing until the cover is stored or it fails; the library then shows the new cover.
  useEffect(() => {
    if (!drawing) return;
    const timer = window.setInterval(async () => {
      try {
        const state = await drawings.get(drawing.id);
        if (!drawingFinished(state.status)) {
          setDrawing({ id: drawing.id, status: state.status });
          return;
        }
        setDrawing(null);
        if (state.status === "done") {
          toast(`${name} has the cover Luna drew, saved in Luna Visia`);
          void client.invalidateQueries();
        } else {
          toast(state.error || `The cover of ${name} could not be drawn.`);
        }
      } catch (failure) {
        setDrawing(null);
        toast(messageOf(failure, `Lost track of the cover of ${name}; it may still appear once drawn.`));
      }
    }, DRAWING_POLL_MS);
    return () => window.clearInterval(timer);
  }, [drawing?.id, name, client, toast]);

  const working = busy || drawing !== null;
  const progress = drawing ? `Luna is ${drawingStage(drawing.status)} the cover` : "";
  // A check that failed (an older backend without drawings, or one that is restarting) says so, not "Checking" forever.
  const check = availability.isError
    ? { available: false, reason: "Luna could not check its image model; reload the page, or try again in a minute." }
    : availability.data;

  return (
    <>
      <button className={className} type="button" disabled={working} aria-busy={working}
        aria-label={progress ? `${progress} of ${name}` : `Add cover art for ${name}`}
        title={progress || "Add cover art: your picture, or one Luna draws; it is stored in Luna Visia"}
        onClick={(event) => { event.stopPropagation(); setChoosing(true); }}>
        {working ? <span className="lv-busy-dot" /> : <ImagePlus size={16} />}
        {label && <span>{busy ? "Storing…" : drawing ? "Drawing…" : label}</span>}
      </button>
      <input ref={input} type="file" hidden accept={settings.cover_upload_types.map((type) => `.${type}`).join(",")}
        onChange={(event) => { void store(event.target.files?.[0]); event.target.value = ""; }} />
      {choosing &&
        createPortal(
          <div onClick={(event) => event.stopPropagation()}>
            <Dialog title={`Cover art for ${name}`} onClose={() => setChoosing(false)}>
              <div className="lv-form">
                <button className="lv-button" type="button" ref={focusOnMount}
                  onClick={() => { setChoosing(false); input.current?.click(); }}>
                  <Upload size={16} /> Upload a picture
                </button>
                <form className="lv-form lv-draw-form" onSubmit={draw}>
                  <p className="lv-draw-note">
                    Or let Luna's own image model draw it on this machine, in a few minutes, with the song's title on it.
                    It is saved in Luna Visia like an upload.
                  </p>
                  <label className="lv-field">
                    What it should show (optional)
                    <input className="lv-input" name="details" maxLength={300} placeholder="a rainy neon street at night…" />
                  </label>
                  {check && !check.available && <p className="lv-alert lv-alert-error">{check.reason}</p>}
                  <button className="lv-button lv-button-primary" type="submit" disabled={!check?.available}>
                    <Sparkles size={16} /> {check ? "Draw it" : "Checking the image model…"}
                  </button>
                </form>
              </div>
            </Dialog>
          </div>,
          document.body,
        )}
    </>
  );
}
