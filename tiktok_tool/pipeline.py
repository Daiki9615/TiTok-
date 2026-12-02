"""取り込み処理の流れ: URL 確認 → 情報取得 → 重複確認 → 音声取得 → 文字起こし → 保存 → 音声削除。"""
from __future__ import annotations

import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from .asr import ModelLoadError
from .fetcher import meta_from_info
from .storage import DataStore
from .urls import parse_many


_ERRORS = [
    (("Unsupported URL",), "動画が見つかりません（URL が間違っているか、動画が削除された可能性があります）"),
    (("private", "Private", "Log into"), "非公開の動画か、ログインが必要な動画のため取得できません"),
    (("removed", "not available", "Video not available", "status code 10204", "10216"), "動画が削除されたか、見られない状態です"),
    (("HTTP Error 429", "Too Many Requests"), "TikTok に一時的に制限されました。時間をおいて再実行してください"),
    (("HTTP Error 403", "Forbidden"), "TikTok に取得を拒否されました。時間をおいて再実行するか、ノートの ▶ を押し直してください"),
    (("Unable to extract", "Unable to download JSON", "JSONDecodeError"), "TikTok 側の仕様変更で取得できない可能性があります。ノートの ▶ を押し直すと最新の取得ソフトが入ります"),
    (("timed out", "Timeout", "Connection", "Temporary failure"), "通信エラーです。時間をおいて再実行してください"),
]


def friendly_error(e: Exception) -> str:
    """よくあるエラーを日本語の説明にする（元のエラーも短く付ける）。"""
    raw = f"{type(e).__name__}: {e}"
    for keys, msg in _ERRORS:
        if any(k in raw for k in keys):
            return f"{msg}（詳細: {raw[:160]}）"
    return f"失敗しました（詳細: {raw[:300]}）"


@dataclass
class ItemResult:
    url: str
    status: str  # "ok" | "skip" | "error"
    message: str
    video_id: str | None = None


@dataclass
class RunReport:
    items: list[ItemResult] = field(default_factory=list)

    def count(self, status: str) -> int:
        return sum(1 for i in self.items if i.status == status)


def run_import(
    text: str,
    store: DataStore,
    fetcher,
    transcriber,
    kind: str = "general",
    labels: list[str] | None = None,
    force: bool = False,
    interval_sec: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[tuple[str, RunReport]]:
    """1 本ずつ処理し、進み具合（メッセージ, ここまでの結果）を順に返す。失敗しても残りは続ける。"""
    report = RunReport()
    valid, invalid = parse_many(text)
    for p in invalid:
        report.items.append(ItemResult(p.raw, "skip", p.error or "無効な URL"))
    total = len(valid)
    if total == 0:
        yield ("処理できる URL がありません", report)
        return

    for n, p in enumerate(valid, 1):
        head = f"{n}/{total} 本目"
        if p.video_id and store.has_video(p.video_id) and not force:
            report.items.append(ItemResult(p.url, "skip", "保存済み（再処理する場合は「保存済みも再処理」をオン）", p.video_id))
            yield (f"{head}: 保存済みのためスキップ", report)
            continue
        workdir = Path(tempfile.mkdtemp(prefix="tiktok_"))
        try:
            yield (f"{head}: 動画情報を取得中…", report)
            info = fetcher.get_info(p.url, workdir)
            meta = meta_from_info(info)
            if store.has_video(meta["id"]) and not force:
                report.items.append(ItemResult(p.url, "skip", "保存済み", meta["id"]))
                yield (f"{head}: 保存済みのためスキップ", report)
                continue
            yield (f"{head}: 音声を取得中…", report)
            audio = fetcher.download(info, workdir)
            yield (f"{head}: 文字起こし中…（{transcriber.name}）", report)
            tr = transcriber.transcribe(audio)
            if not meta.get("duration"):
                meta["duration"] = tr.get("audio_duration")
            old = store.get_video(meta["id"]) if store.has_video(meta["id"]) else {}
            rec = {
                **meta,
                "kind": kind or old.get("kind", "general"),
                "labels": sorted(set((old.get("labels") or []) + (labels or []))),
                "transcript": tr,
                "edited": False,
            }
            store.save_video(rec)
            note = f"完了（{len(tr['text'])} 文字）" if tr["text"] else "完了（話し声が見つかりませんでした。BGM だけの動画の可能性があります）"
            report.items.append(ItemResult(p.url, "ok", note, meta["id"]))
            yield (f"{head}: 完了", report)
        except ModelLoadError as e:  # 音声認識が使えないなら、残りも同じ結果になるので中止する
            report.items.append(ItemResult(p.url, "error", f"音声認識の準備に失敗しました。ノートの ▶ を押し直してください（詳細: {str(e)[:200]}）"))
            for q in valid[n:]:
                report.items.append(ItemResult(q.url, "skip", "音声認識の準備に失敗したため未処理"))
            shutil.rmtree(workdir, ignore_errors=True)
            yield (f"{head}: 音声認識の準備に失敗したため中止しました", report)
            return
        except Exception as e:  # 1 本の失敗で全体を止めない
            report.items.append(ItemResult(p.url, "error", friendly_error(e)))
            yield (f"{head}: 失敗", report)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)  # 音声は必ず削除
        if n < total and interval_sec > 0:
            sleep(interval_sec)

    yield (
        f"終了: 成功 {report.count('ok')} 本 / スキップ {report.count('skip')} 本 / 失敗 {report.count('error')} 本",
        report,
    )
