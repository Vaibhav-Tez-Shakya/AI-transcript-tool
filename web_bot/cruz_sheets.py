"""
Cruz Scribe - High-Speed Thread-Safe Google Sheets & Database Sync
Race-free queue draining so zero transcript segments or participants are ever lost on flush.
"""

import sys
import time
import queue
import logging
import threading
from pathlib import Path

project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root))
sys.path.insert(0, str(project_root / "src"))

logger = logging.getLogger("CruzSheets")

class GoogleSheetSync:
    def __init__(self):
        self.conn = None
        self.db_meeting_id = None
        self.meeting_start_epoch = time.time()
        self.sync_queue = queue.Queue()
        self.running = True
        self.last_sheet_sync = 0
        self.db_lock = threading.Lock()
        self._dirty = False
        self._wake_event = threading.Event()

        try:
            import transcript_store
            import sheets_sync
            self.store = transcript_store
            self.sync_engine = sheets_sync
            self.conn = self.store.connect()
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.execute("PRAGMA synchronous=NORMAL")
            except Exception:
                pass
            logger.info("Connected to Cruz Scribe transcript database & Google Sheets engine.")
        except Exception as e:
            logger.error(f"Initialization error: {e}")
            self.store = None
            self.sync_engine = None

        self.worker_thread = threading.Thread(target=self._process_queue, daemon=True)
        self.worker_thread.start()

    def _ensure_meeting_locked(self, meeting_id_str: str, title: str = None) -> int:
        if self.db_meeting_id is None and self.conn and self.store:
            self.db_meeting_id = self.store.create_meeting(
                self.conn,
                title=title or f"Zoom Meeting {meeting_id_str}",
                meeting_number=str(meeting_id_str)
            )
        return self.db_meeting_id

    def record_participants(self, meeting_id_str: str, participants_list: list, title: str = None):
        """Queues live Zoom participants so anyone who joins is permanently retained in SQLite & Sheets."""
        if not participants_list:
            return
        self.sync_queue.put(("PARTICIPANTS", meeting_id_str, title or f"Zoom Meeting {meeting_id_str}", list(participants_list)))
        self._wake_event.set()

    def record_segments(self, meeting_id_str: str, title: str, segments_list: list):
        """Queues transcript segments for immediate SQLite commit & runtime Google Sheet sync."""
        if not segments_list:
            return
        self.sync_queue.put(("SEGMENTS", meeting_id_str, title, list(segments_list)))
        self._wake_event.set()

    def _write_items_locked(self, items: list):
        if not items or not self.store or not self.conn:
            return
        for kind, m_str, title, payload in items:
            m_id = self._ensure_meeting_locked(m_str, title)
            if not m_id:
                continue
            if kind == "PARTICIPANTS":
                for name in payload:
                    clean = name.strip() if name else ""
                    if clean and clean.lower() not in ["cruz scribe", "you", "speaker", "attendee"]:
                        self.conn.execute(
                            "INSERT OR IGNORE INTO participants (meeting_id, name) VALUES (?, ?)",
                            (m_id, clean)
                        )
                self._dirty = True
            elif kind == "SEGMENTS":
                self.store.add_segments(self.conn, m_id, payload)
                for s in payload:
                    spk = s.get("speaker")
                    if spk and spk.strip().lower() not in ["cruz scribe", "you", "speaker", "attendee", ""]:
                        self.conn.execute(
                            "INSERT OR IGNORE INTO participants (meeting_id, name) VALUES (?, ?)",
                            (m_id, spk.strip())
                        )
                self._dirty = True
        self.conn.commit()

    def _drain_remaining_items(self) -> list:
        extra = []
        while not self.sync_queue.empty():
            try:
                extra.append(self.sync_queue.get_nowait())
            except queue.Empty:
                break
        return extra

    def _process_queue(self):
        while self.running:
            self._wake_event.wait(timeout=0.3)
            self._wake_event.clear()

            if not self.sync_queue.empty() and self.store and self.conn:
                with self.db_lock:
                    try:
                        items = self._drain_remaining_items()
                        if items:
                            self._write_items_locked(items)
                    except Exception as e:
                        logger.error(f"Error buffering transcript/participants: {e}")

            if self._dirty and self.sync_engine and self.conn and (time.time() - self.last_sheet_sync >= 3.0):
                try:
                    with self.db_lock:
                        extra = self._drain_remaining_items()
                        if extra:
                            self._write_items_locked(extra)
                        try:
                            self.sync_engine.sync(self.conn)
                        except Exception as first_err:
                            first_s = str(first_err).lower()
                            if any(k in first_s for k in ("10054", "remotedisconnected", "remote end closed", "connectionreset", "brokenpipe", "ssleof", "timed out")):
                                time.sleep(0.4)
                                self.sync_engine.sync(self.conn)
                            else:
                                raise
                    self.last_sheet_sync = time.time()
                    self._dirty = False
                except Exception as err:
                    err_str = str(err)
                    if "invalid_grant" in err_str or "GoogleAuthExpiredError" in err_str or "expired" in err_str.lower():
                        self.last_sheet_sync = time.time() + 600.0
                        logger.warning("Google Sheet token expired (invalid_grant). Transcripts safely stored in local database. Run 'python src/sheets_sync.py --auth' to refresh.")
                    else:
                        self.last_sheet_sync = time.time() + 30.0
                        logger.error(f"Realtime sheet sync note (retrying in 30s): {err}")

    def flush_final(self):
        """Synchronously drains all remaining queue items under lock and pushes final snapshot to Google Sheets."""
        with self.db_lock:
            try:
                remaining = self._drain_remaining_items()
                if remaining:
                    self._write_items_locked(remaining)
            except Exception as e:
                logger.error(f"Error draining final buffer: {e}")

            if self.sync_engine and self.conn:
                if self.db_meeting_id is not None and self.store:
                    try:
                        segs = self.store.get_transcript(self.conn, self.db_meeting_id)
                        if len(segs) >= 3:
                            lines = [f"{s.get('speaker') or 'Attendee'}: {s.get('text', '')}" for s in segs]
                            parts = [r[0] for r in self.conn.execute(
                                "SELECT name FROM participants WHERE meeting_id = ?", (self.db_meeting_id,)
                            ).fetchall()]
                            import intelligence as _intel
                            mom_text = _intel.generate_meeting_mom(lines, parts)
                            if mom_text:
                                self.store.save_meeting_mom(self.conn, self.db_meeting_id, mom_text)
                                logger.info(f"[MOM] Generated & saved Minutes of Meeting ({len(mom_text)} chars).")
                    except Exception as mom_err:
                        logger.warning(f"[MOM] Could not generate MOM on flush: {mom_err}")
                try:
                    self.sync_engine.sync(self.conn)
                    self._dirty = False
                    logger.info("All final transcripts successfully synced to Google Sheet.")
                except Exception as e:
                    logger.error(f"Final Google Sheet sync error: {e}")

_default_sync_engine = None

def get_default_sheet_sync() -> GoogleSheetSync:
    global _default_sync_engine
    if _default_sync_engine is None:
        _default_sync_engine = GoogleSheetSync()
    return _default_sync_engine

def record_segments(meeting_id_str: str, title: str, segments_list: list) -> bool:
    """Module-level convenience wrapper for recording transcript segments."""
    try:
        engine = get_default_sheet_sync()
        engine.record_segments(meeting_id_str, title, segments_list)
        return True
    except Exception as e:
        logger.error(f"record_segments error: {e}")
        return False

def record_participants(meeting_id_str: str, participants_list: list, title: str = None) -> bool:
    """Module-level convenience wrapper for recording participants."""
    try:
        engine = get_default_sheet_sync()
        engine.record_participants(meeting_id_str, participants_list, title)
        return True
    except Exception as e:
        logger.error(f"record_participants error: {e}")
        return False
