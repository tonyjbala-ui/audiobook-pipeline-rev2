#!/usr/bin/env python3
r"""
Standalone Tool 2 CLI: Clean EPUB 3.0 -> High-Quality, Resumable Audiobook (.m4b + chapter MP3s).

Completely decoupled from PDF/OCR (Tool 1). Consumes any clean EPUB 3.0 in <spine> order:
  1. 2-Channel Ear-Script prep:
     - Spoken normalization (Bible citations, Roman numerals, abbreviations, space-hyphens)
     - Optional pronunciation_lexicon.json phonetic respellings (for obscure/Sanskrit/esoteric terms)
     - Whole-sentence beat grouping (35-65 words, NEVER splits mid-sentence on commas)
     - Variable pause hierarchy (1300 ms heading, 950 ms paragraph, 450 ms intra-paragraph)
  2. Resumable GPU rendering via Higgs Audio V3 4B (zero EQ, temp=1.15, top_p=0.98):
     - Saves each beat to <out>/beats/chXX_bYYY.wav with 15 ms edge fades
     - Skips existing valid beats on restart (zero lost work)
  3. Deterministic mastering (-16 LUFS / -1.6 dBTP two-pass ffmpeg loudnorm, zero EQ)
  4. Chaptered .m4b packaging with embedded EPUB cover art and metadata.

Usage:
    # Dry-run script inspection (CPU, 1 second)
    python render_book.py book.epub --out ./out_book --chapters 1 --dry-run

    # Render Chapter 1 with locked JK British voice on Higgs V3 4B
    C:\Users\fight\Projects\VoxCPM2\venv\Scripts\python.exe render_book.py book.epub --out ./out_book --voice jk-british --chapters 1

    # Render full book to .m4b (resumable)
    C:\Users\fight\Projects\VoxCPM2\venv\Scripts\python.exe render_book.py book.epub --out ./out_book --voice jk-british
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import numpy as np
import soundfile as sf

REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_LEXICON = REPO_ROOT / "config" / "pronunciation_lexicon.json"

# Built-in voice presets mapped to Anthony's locked references on this machine
VOICE_PRESETS = {
    "jk-british": (
        Path(r"C:\tts\voices\jk-british\ref_jkbritish_01.wav"),
        Path(r"C:\tts\voices\jk-british\ref_jkbritish_01.txt"),
    ),
    "beasley": (
        Path(r"C:\tts\voices\beasely\ref_cut.wav"),
        Path(r"C:\tts\voices\beasely\ref_text.txt"),
    ),
    "ggardener": (
        Path(r"C:\tts\voices\anthony-voice\ref_anthony_01.wav"),
        Path(r"C:\tts\voices\anthony-voice\ref_anthony_01.txt"),
    ),
    "indian-charon": (
        Path(r"C:\tts\voices\indian-clone\ref_Charon_A1.wav"),
        Path(r"C:\tts\voices\indian-clone\ref_Charon_A1.txt"),
    ),
}

# Common Bible book abbreviations for spoken expansion
BIBLE_BOOKS = {
    "Gen.": "Genesis", "Ex.": "Exodus", "Exod.": "Exodus", "Lev.": "Leviticus",
    "Num.": "Numbers", "Deut.": "Deuteronomy", "Josh.": "Joshua", "Judg.": "Judges",
    "I Sam.": "First Samuel", "II Sam.": "Second Samuel",
    "I Kings": "First Kings", "II Kings": "Second Kings",
    "I Chron.": "First Chronicles", "II Chron.": "Second Chronicles",
    "Ps.": "Psalm", "Psa.": "Psalm", "Prov.": "Proverbs", "Eccl.": "Ecclesiastes",
    "Isa.": "Isaiah", "Jer.": "Jeremiah", "Ezek.": "Ezekiel", "Dan.": "Daniel",
    "Matt.": "Matthew", "Rom.": "Romans",
    "I Cor.": "First Corinthians", "II Cor.": "Second Corinthians",
    "Gal.": "Galatians", "Eph.": "Ephesians", "Phil.": "Philippians",
    "Col.": "Colossians", "I Thess.": "First Thessalonians", "II Thess.": "Second Thessalonians",
    "I Tim.": "First Timothy", "II Tim.": "Second Timothy", "Heb.": "Hebrews",
    "Jas.": "James", "I Pet.": "First Peter", "II Pet.": "Second Peter",
    "I John": "First John", "Rev.": "Revelation",
}

SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"\u201c'\u2018])")


def _load_lexicon(path: Path | None) -> dict[str, str]:
    """Load word -> spoken respelling map (only entries with a non-empty 'say' value)."""
    if not path or not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, str] = {}
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, dict) and v.get("say"):
                out[k] = str(v["say"])
            elif isinstance(v, str) and v.strip():
                out[k] = v.strip()
    return out


def _expand_citations(text: str) -> str:
    # Expand "(Heb. 13:8)" or "Ex. 15:25, 26" -> "Hebrews, chapter 13, verse 8"
    for abbr, full in BIBLE_BOOKS.items():
        pat = re.compile(
            r"\b" + re.escape(abbr) + r"\s*(\d+):(\d+)(?:\s*[-,\u2013]\s*(\d+))?",
            re.IGNORECASE,
        )
        def _rep(m: re.Match, full_name: str = full) -> str:
            ch, v1, v2 = m.group(1), m.group(2), m.group(3)
            if v2:
                return f"{full_name}, chapter {ch}, verses {v1} through {v2}"
            return f"{full_name}, chapter {ch}, verse {v1}"
        text = pat.sub(_rep, text)
    # Expand standalone "v. 13" / "vv. 4-6"
    text = re.sub(r"\bvv\.\s*(\d+)\s*[-,\u2013]\s*(\d+)", r"verses \1 through \2", text)
    text = re.sub(r"\bv\.\s*(\d+)", r"verse \1", text)
    # Common Latin/editorial abbreviations
    text = re.sub(r"\bi\.e\.,?", "that is,", text)
    text = re.sub(r"\be\.g\.,?", "for example,", text)
    text = re.sub(r"\bviz\.,?", "namely,", text)
    text = re.sub(r"\betc\.", "et cetera.", text)
    return text


def _apply_ear_prep(text: str, lexicon: dict[str, str]) -> str:
    # Rejoin broken space-hyphens
    text = re.sub(r"\b([A-Za-z]{2,})-\s+([a-z]{2,})\b", r"\1\2", text)
    # Clean archaic spaced semicolons/colons
    text = re.sub(r"\s+([;:,?!.])", r"\1", text)
    # Strip inline footnote brackets like [14] or [1]
    text = re.sub(r"\[\d+\]", "", text)
    # Expand Bible & editorial citations
    text = _expand_citations(text)
    # Apply pronunciation lexicon respellings (whole-word, case-insensitive)
    for word, say in lexicon.items():
        text = re.sub(rf"\b{re.escape(word)}\b", say, text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_epub_spine(epub_path: Path) -> tuple[dict, list[dict], bytes | None]:
    """Read EPUB 3.0 metadata, chapters in exact <spine> order, and embedded cover bytes."""
    with zipfile.ZipFile(epub_path, "r") as zf:
        opf = ET.fromstring(zf.read("OEBPS/content.opf"))
        ns = {"opf": "http://www.idpf.org/2007/opf", "dc": "http://purl.org/dc/elements/1.1/"}
        title_el = opf.find(".//dc:title", ns)
        creator_el = opf.find(".//dc:creator", ns)
        meta = {
            "title": (title_el.text or epub_path.stem).strip() if title_el is not None else epub_path.stem,
            "author": (creator_el.text or "Unknown").strip() if creator_el is not None else "Unknown",
        }
        manifest = {
            el.attrib["id"]: el.attrib["href"]
            for el in opf.findall(".//opf:manifest/opf:item", ns)
            if "id" in el.attrib and "href" in el.attrib
        }
        cover_bytes = zf.read("OEBPS/cover.jpg") if "OEBPS/cover.jpg" in zf.namelist() else None

        chapters: list[dict] = []
        skip_ids = {"cover", "title", "titlepage", "nav"}
        for ir in opf.findall(".//opf:spine/opf:itemref", ns):
            idref = ir.attrib.get("idref", "")
            if not idref or idref.lower() in skip_ids:
                continue
            href = manifest.get(idref)
            if not href:
                continue
            arc = f"OEBPS/{href}" if not href.startswith("OEBPS/") else href
            if arc not in zf.namelist():
                continue
            root = ET.fromstring(zf.read(arc).decode("utf-8", errors="replace"))
            h1 = next(("".join(el.itertext()).strip() for el in root.iter() if el.tag.endswith("}h1") or el.tag == "h1"), "")
            paras = [
                " ".join("".join(el.itertext()).split())
                for el in root.iter()
                if el.tag.endswith("}p") or el.tag == "p"
            ]
            paras = [p for p in paras if p]
            if not paras:
                continue
            # Skip noisy front-matter stubs (e.g., Front Matter copyright/TOC < 600 words)
            if h1.lower() in ("front matter", "contents", "table of contents") and sum(len(p.split()) for p in paras) < 600:
                continue
            chapters.append({"index": len(chapters) + 1, "title": h1 or f"Chapter {len(chapters) + 1}", "paragraphs": paras})

    return meta, chapters, cover_bytes


def build_chapter_beats(chapter: dict, lexicon: dict[str, str], max_beat_words: int = 60) -> list[dict]:
    """Group paragraphs into unbroken whole-sentence beats (never split mid-sentence)."""
    beats: list[dict] = []
    heading = _apply_ear_prep(chapter["title"], lexicon)
    if heading:
        beats.append({"role": "heading", "pause_after_ms": 1300, "text": heading})

    for p_idx, raw_para in enumerate(chapter["paragraphs"]):
        clean_p = _apply_ear_prep(raw_para, lexicon)
        if not clean_p:
            continue
        sents = [s.strip() for s in SENT_SPLIT_RE.split(clean_p) if s.strip()]
        buf: list[str] = []
        buf_w = 0
        for s in sents:
            sw = len(s.split())
            if buf and buf_w + sw > max_beat_words:
                beats.append({"role": "body", "pause_after_ms": 450, "text": " ".join(buf)})
                buf, buf_w = [s], sw
            else:
                buf.append(s)
                buf_w += sw
        if buf:
            pause = 950 if p_idx < len(chapter["paragraphs"]) - 1 else 0
            beats.append({"role": "body", "pause_after_ms": pause, "text": " ".join(buf)})
    return beats


def parse_chapter_selection(spec: str | None, total: int) -> list[int]:
    if not spec or spec.lower() == "all":
        return list(range(1, total + 1))
    picked: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            picked.update(range(int(a), int(b) + 1))
        else:
            picked.add(int(part))
    return sorted(i for i in picked if 1 <= i <= total)


def master_wav_to_mp3(raw_wav: Path, out_mp3: Path) -> None:
    """Two-pass ffmpeg loudnorm (-16 LUFS / -1.6 dBTP, zero EQ boost, 48 kHz mono 160k MP3)."""
    p1 = subprocess.run(
        ["ffmpeg", "-v", "info", "-i", str(raw_wav), "-af", "loudnorm=I=-16:TP=-1.6:LRA=11:print_format=json", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", p1.stderr, re.S)
    if m:
        st = json.loads(m.group(0))
        af = (
            f"loudnorm=I=-16:TP=-1.6:LRA=11:linear=true:"
            f"measured_I={st['input_i']}:measured_TP={st['input_tp']}:"
            f"measured_LRA={st['input_lra']}:measured_thresh={st['input_thresh']}:"
            f"offset={st['target_offset']}"
        )
    else:
        af = "loudnorm=I=-16:TP=-1.6:LRA=11"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(raw_wav), "-af", af, "-ar", "48000", "-ac", "1", "-b:a", "160k", str(out_mp3)],
        check=True,
    )


def build_m4b(chapter_mp3s: list[tuple[str, Path]], meta: dict, cover_bytes: bytes | None, out_m4b: Path) -> None:
    """Assemble chapter MP3s + cover art + chapter markers into a single .m4b audiobook."""
    work = out_m4b.parent / "_m4b_work"
    work.mkdir(parents=True, exist_ok=True)
    concat_file = work / "concat.txt"
    ffmeta = work / "chapters.ffmeta"

    lines = []
    meta_lines = [";FFMETADATA1", f"title={meta['title']}", f"artist={meta['author']}", f"album={meta['title']}"]
    cursor_ms = 0
    for ch_title, mp3 in chapter_mp3s:
        lines.append(f"file '{mp3.resolve().as_posix()}'")
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(mp3)],
            capture_output=True, text=True, check=True,
        )
        dur_ms = int(round(float(probe.stdout.strip()) * 1000))
        meta_lines.extend([
            "[CHAPTER]", "TIMEBASE=1/1000",
            f"START={cursor_ms}", f"END={cursor_ms + dur_ms}",
            f"title={ch_title}",
        ])
        cursor_ms += dur_ms

    concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ffmeta.write_text("\n".join(meta_lines) + "\n", encoding="utf-8")

    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file), "-i", str(ffmeta)]
    if cover_bytes:
        cov_path = work / "cover.jpg"
        cov_path.write_bytes(cover_bytes)
        cmd.extend(["-i", str(cov_path), "-map", "0:a", "-map", "2:v", "-map_metadata", "1", "-disposition:v:0", "attached_pic", "-c:v", "copy"])
    else:
        cmd.extend(["-map", "0:a", "-map_metadata", "1"])
    cmd.extend(["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out_m4b)])
    subprocess.run(cmd, check=True)
    shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Tool 2: Resumable Clean EPUB -> .m4b Audiobook Studio (Higgs V3 4B)")
    ap.add_argument("epub", type=Path, help="Input clean EPUB 3.0")
    ap.add_argument("--out", type=Path, required=True, help="Output folder")
    ap.add_argument("--voice", default="jk-british", choices=sorted(VOICE_PRESETS.keys()))
    ap.add_argument("--ref-wav", type=Path, help="Custom reference WAV (overrides --voice)")
    ap.add_argument("--ref-txt", type=Path, help="Custom reference transcript TXT (overrides --voice)")
    ap.add_argument("--chapters", default="all", help="Chapter indices, e.g. '1' or '1-3' or 'all'")
    ap.add_argument("--lexicon", type=Path, default=DEFAULT_LEXICON)
    ap.add_argument("--max-beat-words", type=int, default=60)
    ap.add_argument("--dry-run", action="store_true", help="Write ear_script.json only; skip GPU render")
    args = ap.parse_args()

    lexicon = _load_lexicon(args.lexicon)
    meta, chapters, cover_bytes = parse_epub_spine(args.epub)
    selected = parse_chapter_selection(args.chapters, len(chapters))

    args.out.mkdir(parents=True, exist_ok=True)
    script_out = {"metadata": meta, "voice": args.voice, "chapters": []}
    for idx in selected:
        ch = chapters[idx - 1]
        beats = build_chapter_beats(ch, lexicon, max_beat_words=args.max_beat_words)
        script_out["chapters"].append({
            "number": idx,
            "title": ch["title"],
            "beat_count": len(beats),
            "words": sum(len(b["text"].split()) for b in beats),
            "beats": beats,
        })

    script_path = args.out / "ear_script.json"
    script_path.write_text(json.dumps(script_out, indent=2, ensure_ascii=False), encoding="utf-8")
    total_beats = sum(c["beat_count"] for c in script_out["chapters"])
    total_words = sum(c["words"] for c in script_out["chapters"])
    print(f"Prepared {meta['title']} ({meta['author']}) | {len(selected)} ch | {total_beats} beats | {total_words:,} words -> {script_path}", flush=True)

    if args.dry_run:
        return 0

    ref_wav, ref_txt_path = (args.ref_wav, args.ref_txt) if (args.ref_wav and args.ref_txt) else VOICE_PRESETS[args.voice]
    ref_txt = ref_txt_path.read_text(encoding="utf-8-sig").strip()
    ref, ref_sr = sf.read(str(ref_wav), dtype="float32")
    if ref.ndim > 1:
        ref = ref.mean(1)

    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    repo = "multimodalart/higgs-audio-v3-tts-4b-transformers"
    t_load = time.time()
    print(f"Loading Higgs Audio V3 4B on CUDA (voice={args.voice})...", flush=True)
    tok = AutoTokenizer.from_pretrained(repo)
    hm = AutoModelForCausalLM.from_pretrained(repo, trust_remote_code=True, dtype=torch.bfloat16).to("cuda").eval()
    sr = hm.config.sample_rate
    ref_tensor = torch.from_numpy(ref).unsqueeze(0)
    print(f"Loaded in {time.time() - t_load:.1f}s (sr={sr})", flush=True)

    beats_dir = args.out / "beats"
    beats_dir.mkdir(parents=True, exist_ok=True)
    chapter_mp3s: list[tuple[str, Path]] = []

    for ch in script_out["chapters"]:
        cnum = ch["number"]
        ch_mp3 = args.out / f"ch{cnum:02d}.mp3"
        if ch_mp3.exists() and ch_mp3.stat().st_size > 10_000:
            print(f"[Ch {cnum:02d}] CACHED MP3: {ch_mp3.name}", flush=True)
            chapter_mp3s.append((ch["title"], ch_mp3))
            continue

        pieces = []
        for b_idx, beat in enumerate(ch["beats"], 1):
            b_wav = beats_dir / f"ch{cnum:02d}_b{b_idx:03d}.wav"
            if b_wav.exists():
                w, _ = sf.read(str(b_wav), dtype="float32")
            else:
                t0 = time.time()
                torch.manual_seed(1)
                w = hm.generate_speech(
                    beat["text"], tok,
                    reference_audio=ref_tensor, reference_sample_rate=ref_sr, reference_text=ref_txt,
                    temperature=1.15, top_p=0.98, max_new_tokens=4096,
                ).numpy().astype(np.float32)
                fade = min(int(sr * 0.015), len(w) // 4)
                if fade > 0:
                    w[:fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)
                    w[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
                sf.write(str(b_wav), w, sr)
                dur = len(w) / sr
                print(f"  [Ch {cnum:02d} {b_idx:03d}/{ch['beat_count']:03d}] {dur:5.1f}s | {time.time()-t0:4.1f}s GPU", flush=True)

            pieces.append(w)
            pause_ms = int(beat.get("pause_after_ms", 0))
            if pause_ms > 0 and b_idx < ch["beat_count"]:
                pieces.append(np.zeros(int(sr * pause_ms / 1000.0), dtype=np.float32))

        full = np.concatenate(pieces)
        full = full / max(1e-9, float(np.max(np.abs(full)))) * 0.9
        raw_ch = args.out / f"ch{cnum:02d}_raw.wav"
        sf.write(str(raw_ch), full, sr)
        master_wav_to_mp3(raw_ch, ch_mp3)
        raw_ch.unlink(missing_ok=True)
        print(f"[Ch {cnum:02d}] MASTERED: {ch_mp3.name} ({len(full)/sr/60:.2f} min)", flush=True)
        chapter_mp3s.append((ch["title"], ch_mp3))

    safe_name = re.sub(r'[<>:"/\\|?*]+', "_", f"{meta['author']} - {meta['title']}").strip(" .")
    out_m4b = args.out / f"{safe_name}.m4b"
    build_m4b(chapter_mp3s, meta, cover_bytes, out_m4b)
    print(f"\nPACKAGED AUDIOBOOK: {out_m4b} ({out_m4b.stat().st_size / (1024*1024):.1f} MB)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
