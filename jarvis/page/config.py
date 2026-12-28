"""Settings and words of the page.

Numbers that decide what shows up live in PageConfig. Every word the owner
reads lives in WORDS, so the page can be reworded without touching logic.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, fields
from pathlib import Path


@dataclass(frozen=True)
class PageConfig:
    language: str = "id"  # "id" (Indonesian) or "en"
    silent_after_days: int = 3  # an open task nobody touched for this long is "silent"
    recent_done_days: int = 7  # how far back the "done" tab looks
    notes_days: int = 14  # how far back the "Jarvis notes" tab looks
    notes_on_today_hours: int = 24  # page problems this fresh also show on the first tab
    push_lasts_until_midnight: bool = True  # "push today" is for today only
    max_expense_rows: int = 300  # the expenses tab lists at most this many rows (the totals count them all)


def load_page_config(root: Path | str) -> PageConfig:
    """Reads the optional "page" block of <root>/settings.json. Unknown keys are ignored."""
    path = Path(root) / "settings.json"
    block = json.loads(path.read_text(encoding="utf-8")).get("page", {}) if path.exists() else {}
    return checked(PageConfig(), **block)


def checked(config: PageConfig, **changes) -> PageConfig:
    """`config` with the given settings changed. A setting of the wrong kind
    (text where a number belongs, say) is left at its old value instead of
    breaking the page."""
    good = {}
    for f in fields(PageConfig):
        if f.name in changes and type(changes[f.name]) is type(getattr(config, f.name)):
            good[f.name] = changes[f.name]
    return PageConfig(**{**{f.name: getattr(config, f.name) for f in fields(PageConfig)}, **good})


WORDS = {
    "id": {
        "tab_today": "Hari ini", "tab_all": "Semua tugas", "tab_done": "Selesai", "tab_notes": "Catatan Jarvis",
        "tab_box": "Pengetahuan", "box_title": "Kotak pengetahuan Jarvis",
        "box_notes": ["Satu baris = satu hal yang perlu Jarvis tahu. Tulis di bawah baris \"Topik\". Perubahan dibaca dalam ±1 menit.",
                      "Apa pun yang ditulis di sini bisa diulang Jarvis ke siapa saja di grup. Jangan tulis angka keuangan pribadi atau rahasia.",
                      "Kalau baris di sini berbeda dengan dokumen SOP yang lama, baris di sini yang dipakai."],
        "box_h_topic": "Topik", "box_h_text": "Yang perlu Jarvis tahu", "box_h_status": "Status (diisi Jarvis)",
        "box_h_business": "Bisnis",
        "box_example_topic": "Contoh: jam buka", "box_example_text": "Toko buka Senin sampai Sabtu, jam 08.00 sampai 17.00.",
        "box_read": "Terbaca ✓", "box_example": "Contoh, tidak dipakai", "box_no_text": "Kosong: isi kolom B",
        "box_too_long": "Terlalu panjang: maksimal {n} huruf", "box_full": "Kotak penuh: belum terbaca",
        "box_which_business": "Isi kolom Bisnis: {keys}",
        "title": "Apa yang perlu Ko hari ini?",
        "status": "Jarvis", "last_read": "Pesan terakhir", "last_check": "Halaman dicek",
        "connected": "🟢 terhubung", "starting": "🟡 baru menyala, tunggu sebentar",
        "listening_only": "🟢 terhubung (hanya membaca, belum membalas)", "disconnected": "🔴 TIDAK terhubung ke WhatsApp", "unknown": "⚪ belum terhubung ke WhatsApp",
        "never": "belum ada",
        # the alarm rows under "Halaman dicek" (from jarvis/health.py)
        "down_since": "{state}. Terputus sejak {since}, sudah {length}. Pesan selama itu tidak terbaca",
        "dur_short": "kurang dari 10 menit", "dur_minutes": "{n} menit", "dur_hour": "1 jam", "dur_hours": "{n} jam",
        "dur_days": "{n} hari",
        "spending": "Biaya AI", "spend_of": "${spent} dari ${limit}", "spend_share": " ({n}%)",
        "spend_reached": " (BATAS TERCAPAI)",
        "backup": "Cadangan", "backup_last": "terakhir berhasil {at}", "backup_none": "BELUM ADA",
        "backup_none_yet": "belum ada", "backup_overdue": "TERLAMBAT: {last}", "backup_failed": "GAGAL: {last}",
        "backup_offsite": "{last} (salinan lewat email gagal)",
        "summary": "Ringkasan",
        "sum_today": "Hari ini: {new} baru, {done} selesai, {late} telat, {silent} sepi, {open} masih jalan",
        "sum_yesterday": "Kemarin: {new} baru, {done} selesai",
        "sec_late": "🔴 Telat", "sec_due": "🟡 Jatuh tempo hari ini", "sec_push": "🔥 Didorong hari ini",
        "sec_silent": "💤 Sepi (tidak ada kabar)", "sec_routine": "🔁 Rutin",
        "sec_maybe": "❓ Mungkin tugas? (Jarvis ragu)",
        "sec_notes": "⚠️ Jarvis perlu Ko", "nothing_today": "Tidak ada yang mendesak hari ini 👍",
        "none": "(kosong)",
        "h_business": "Bisnis", "h_task": "Tugas", "h_owner": "PIC", "h_deadline": "Deadline",
        "h_updated": "Update terakhir", "h_why": "Keterangan", "h_done": "Selesai", "h_push": "Dorong hari ini",
        "h_decision": "Tugas?", "h_closed": "Ditutup", "h_status": "Status", "h_reopen": "Buka lagi",
        "h_when": "Waktu", "h_detail": "Catatan",
        "accept": "Ya, tugas", "dismiss": "Bukan",
        "late_by": "telat {n} hari", "due_today": "hari ini", "pushed": "didorong", "silent_for": "sepi {n} hari",
        "items": "{n} barang", "st_done": "selesai", "st_cancelled": "dibatalkan",
        "how_to": "Centang untuk menyelesaikan atau mendorong. PIC dan deadline bisa diganti langsung. Jarvis membaca perubahan dalam ±1 menit.",
        "conflict": "Di halaman {field} {task} diubah jadi \"{wanted}\", tapi sementara itu di chat sudah jadi \"{current}\". Aku pakai yang dari chat. Ubah lagi kalau memang mau.",
        "two_answers": "{field} {task} diisi berbeda di dua tempat di halaman. Tidak aku ubah.",
        "bad_owner": "PIC \"{value}\" untuk {task} bukan anggota {business}. Tidak aku ubah.",
        "bad_date": "Deadline \"{value}\" untuk {task} bukan tanggal yang aku paham (contoh: 2027-01-31 atau 31/1). Tidak aku ubah.",
        "bad_value": "Isi \"{value}\" di kolom {field} untuk {task} tidak aku paham. Tidak aku ubah.",
        "broken": "Perubahan untuk {task} gagal disimpan ({problem}). Tidak aku ubah.",
        "gone": "Baris {task} di halaman tidak cocok dengan tugas mana pun. Aku abaikan.",
        "f_status": "status", "f_push_today": "dorong hari ini", "f_owner": "PIC", "f_deadline": "deadline",
        "kinds": {"page_conflict": "bentrok dengan chat", "page_rejected_edit": "isian tidak dipakai",
                  "unknown_sender": "pengirim tidak dikenal", "model_error": "Jarvis gagal membaca",
                  "rejected_action": "Jarvis salah langkah", "budget_exceeded": "batas biaya",
                  "knowledge_gap": "Jarvis belum tahu",
                  "routine_missed": "rutin terlewat", "routines_unreadable": "daftar rutin tidak terbaca",
                  # from the WhatsApp connection
                  "send_failed": "gagal kirim", "reply_not_sent": "balasan tidak terkirim",
                  "connection_gap": "sempat terputus", "message_not_stored": "pesan tidak tersimpan",
                  "photo_unread": "foto tidak terbaca", "member_learned": "anggota baru dikenali",
                  # from the expense book
                  "expense_same_ref": "nomor referensi sama, jumlah beda",
                  "expense_payer_unknown": "pembayar bukan anggota",
                  "expense_reimbursed_changed": "sudah diganti, lalu diubah",
                  "expense_payback_dropped": "transfer ganti uang, tidak dicatat",
                  "page_expenses_unreadable": "buku pengeluaran tidak terbaca"},
        # the expenses tab (only drawn when a business has the "expenses" feature)
        "tab_expenses": "Pengeluaran", "exp_title": "Pengeluaran",
        "exp_how_to": "Diisi Jarvis dari chat. Centang \"Batal\" kalau sebuah catatan salah: catatan itu dibatalkan dan tidak dihitung lagi. Centang \"Sudah diganti\" kalau uang pribadi yang dipakai sudah dikembalikan ke orangnya. Jarvis membaca centang dalam ±1 menit.",
        "exp_today": "Hari ini", "exp_week": "Minggu ini", "exp_month": "Bulan ini ({month})",
        "exp_last_month": "Bulan lalu ({month})", "exp_count": "{n} catatan", "exp_count_one": "{n} catatan",
        "exp_by_category": "Bulan ini per kategori", "exp_by_payer": "Bulan ini per pembayar",
        "exp_no_category": "lainnya", "exp_no_payer": "(tidak dicatat)",
        "exp_list": "Daftar bulan ini dan bulan lalu (yang lebih lama hanya kalau belum diganti)",
        "exp_more": "+{n} lagi tidak ditampilkan",
        "exp_owed": "Belum diganti", "exp_reimbursed_on": "✓ {day}",
        "h_reimburse_to": "Diganti ke", "h_reimbursed": "Sudah diganti",
        "exp_conflict_reimbursed": "Di halaman pengeluaran {expense} dicentang sudah diganti, tapi sementara itu di chat catatannya sudah diubah. Tidak aku tandai. Centang lagi kalau memang sudah diganti.",
        "f_reimbursed": "Sudah diganti",
        "h_date": "Tanggal", "h_what": "Keterangan", "h_amount": "Jumlah", "h_category": "Kategori",
        "h_paid_by": "Dibayar oleh", "h_paid_to": "Dibayar ke", "h_method": "Cara", "h_note": "Catatan", "h_id": "ID",
        "h_void": "Batal",
        "exp_on_today": "Pengeluaran hari ini: {today}, bulan ini: {month}",
        "exp_conflict": "Di halaman pengeluaran {expense} dicentang batal, tapi sementara itu di chat catatannya sudah diubah. Tidak aku batalkan. Centang lagi kalau memang mau.",
        "exp_gone": "Baris {expense} di halaman tidak cocok dengan pengeluaran mana pun. Aku abaikan.",
        "exp_unreadable": "Buku pengeluaran tidak bisa dibaca untuk halaman ini ({fault}). Tab Pengeluaran tidak digambar; tugas tetap tampil.",
        "f_void": "Batal",
        "months": ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"],
    },
    "en": {
        "tab_today": "Today", "tab_all": "All tasks", "tab_done": "Done", "tab_notes": "Jarvis notes",
        "tab_box": "Knowledge", "box_title": "Jarvis's knowledge box",
        "box_notes": ["One row = one thing Jarvis should know. Type below the \"Topic\" row. Changes are read within about a minute.",
                      "Anything written here can be repeated by Jarvis to anyone in the group. No private finance figures or secrets.",
                      "Where a row here and the older SOP documents disagree, the row here wins."],
        "box_h_topic": "Topic", "box_h_text": "What Jarvis should know", "box_h_status": "Status (filled in by Jarvis)",
        "box_h_business": "Business",
        "box_example_topic": "Example: opening hours", "box_example_text": "The shop is open Monday to Saturday, 08.00 to 17.00.",
        "box_read": "Read ✓", "box_example": "Example, not used", "box_no_text": "Empty: fill in column B",
        "box_too_long": "Too long: at most {n} characters", "box_full": "Box full: not read yet",
        "box_which_business": "Fill in the Business column: {keys}",
        "title": "What needs me today?",
        "status": "Jarvis", "last_read": "Last message", "last_check": "Page checked",
        "connected": "🟢 connected", "starting": "🟡 just started, one moment",
        "listening_only": "🟢 connected (reading only, not replying yet)", "disconnected": "🔴 NOT connected to WhatsApp", "unknown": "⚪ not connected to WhatsApp yet",
        "never": "none yet",
        "down_since": "{state}. Down since {since}, {length} by now. Messages written in that time were not read",
        "dur_short": "less than 10 minutes", "dur_minutes": "{n} minutes", "dur_hour": "1 hour", "dur_hours": "{n} hours",
        "dur_days": "{n} days",
        "spending": "AI cost", "spend_of": "${spent} of ${limit}", "spend_share": " ({n}%)",
        "spend_reached": " (LIMIT REACHED)",
        "backup": "Backup", "backup_last": "last good one {at}", "backup_none": "NONE YET",
        "backup_none_yet": "none yet", "backup_overdue": "OVERDUE: {last}", "backup_failed": "FAILED: {last}",
        "backup_offsite": "{last} (copy by email failed)",
        "summary": "Summary",
        "sum_today": "Today: {new} new, {done} finished, {late} late, {silent} silent, {open} still open",
        "sum_yesterday": "Yesterday: {new} new, {done} finished",
        "sec_late": "🔴 Late", "sec_due": "🟡 Due today", "sec_push": "🔥 Pushed today",
        "sec_silent": "💤 Silent (no news)", "sec_routine": "🔁 Routine",
        "sec_maybe": "❓ Maybe a task? (Jarvis was unsure)",
        "sec_notes": "⚠️ Jarvis needs you", "nothing_today": "Nothing urgent today 👍",
        "none": "(empty)",
        "h_business": "Business", "h_task": "Task", "h_owner": "Owner", "h_deadline": "Deadline",
        "h_updated": "Last update", "h_why": "Why here", "h_done": "Done", "h_push": "Push today",
        "h_decision": "A task?", "h_closed": "Closed", "h_status": "Status", "h_reopen": "Reopen",
        "h_when": "When", "h_detail": "Note",
        "accept": "Yes, a task", "dismiss": "No",
        "late_by": "{n} days late", "due_today": "today", "pushed": "pushed", "silent_for": "silent {n} days",
        "items": "{n} items", "st_done": "done", "st_cancelled": "cancelled",
        "how_to": "Tick to finish or push. Owner and deadline can be changed in place. Jarvis reads changes within about a minute.",
        "conflict": "On the page the {field} of {task} was set to \"{wanted}\", but meanwhile the chat set it to \"{current}\". I kept the chat's. Change it again if you still want to.",
        "two_answers": "The {field} of {task} was filled in differently in two places on the page. I changed nothing.",
        "bad_owner": "Owner \"{value}\" for {task} is not a member of {business}. I changed nothing.",
        "bad_date": "Deadline \"{value}\" for {task} is not a date I understand (try 2027-01-31 or 31/1). I changed nothing.",
        "bad_value": "I do not understand \"{value}\" in the {field} column for {task}. I changed nothing.",
        "broken": "The change for {task} could not be saved ({problem}). I changed nothing.",
        "gone": "The row {task} on the page matches no task. I ignored it.",
        "f_status": "status", "f_push_today": "push today", "f_owner": "owner", "f_deadline": "deadline",
        "kinds": {"page_conflict": "clash with the chat", "page_rejected_edit": "entry not used",
                  "unknown_sender": "unknown sender", "model_error": "Jarvis could not read",
                  "rejected_action": "Jarvis misstep", "budget_exceeded": "cost limit",
                  "knowledge_gap": "Jarvis did not know",
                  "routine_missed": "routine missed", "routines_unreadable": "routine list unreadable",
                  "send_failed": "sending failed", "reply_not_sent": "reply not sent",
                  "connection_gap": "was disconnected", "message_not_stored": "message not stored",
                  "photo_unread": "photo not read", "member_learned": "member learned",
                  "expense_same_ref": "same reference, other amount",
                  "expense_payer_unknown": "payer is not a member",
                  "expense_reimbursed_changed": "paid back, then changed",
                  "expense_payback_dropped": "pay-back transfer, not recorded",
                  "page_expenses_unreadable": "expense book unreadable"},
        "tab_expenses": "Expenses", "exp_title": "Expenses",
        "exp_how_to": "Filled in by Jarvis from the chat. Tick \"Void\" when an entry is wrong: it is cancelled and no longer counted. Tick \"Paid back\" when the member who paid with their own money got it back. Jarvis reads the tick within about a minute.",
        "exp_today": "Today", "exp_week": "This week", "exp_month": "This month ({month})",
        "exp_last_month": "Last month ({month})", "exp_count": "{n} entries", "exp_count_one": "{n} entry",
        "exp_by_category": "This month by category", "exp_by_payer": "This month by payer",
        "exp_no_category": "other", "exp_no_payer": "(not recorded)",
        "exp_list": "This month and last month (older ones only while still owed)", "exp_more": "+{n} more not shown",
        "exp_owed": "Still owed", "exp_reimbursed_on": "✓ {day}",
        "h_reimburse_to": "Owed to", "h_reimbursed": "Paid back",
        "exp_conflict_reimbursed": "On the page expense {expense} was ticked as paid back, but meanwhile the entry was changed in the chat. I did not mark it. Tick again if it really was paid back.",
        "f_reimbursed": "Paid back",
        "h_date": "Date", "h_what": "What", "h_amount": "Amount", "h_category": "Category",
        "h_paid_by": "Paid by", "h_paid_to": "Paid to", "h_method": "Method", "h_note": "Note", "h_id": "ID",
        "h_void": "Void",
        "exp_on_today": "Expenses today: {today}, this month: {month}",
        "exp_conflict": "On the page the expense {expense} was ticked void, but meanwhile the entry was changed in the chat. I did not void it. Tick it again if you still want to.",
        "exp_gone": "The row {expense} on the page matches no expense. I ignored it.",
        "exp_unreadable": "The expense book could not be read for this page ({fault}). The Expenses tab was not drawn; the tasks still show.",
        "f_void": "Void",
        "months": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    },
}


def words(config: PageConfig) -> dict:
    return WORDS.get(config.language, WORDS["id"])
