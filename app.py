"""DompetKu (versi OOP) - backend Flask + MySQL.
Jalankan: python app.py  (lalu buka http://127.0.0.1:5000)
Install : pip install flask mysql-connector-python
Struktur: app.py + templates/index.html

Susunan kelas:
  Database               -> koneksi & eksekusi SQL (enkapsulasi)
  Catatan (abstrak)      -> induk model uang
    Transaksi, Tabungan  -> turunan (pewarisan) + aturan validasi sendiri (polimorfisme)
  TargetTabungan         -> model target menabung
  Repository (abstrak)   -> kontrak CRUD (abstraksi)
    TransaksiRepository, TabunganRepository, TargetRepository
  Pengguna               -> PIN (hash), profil, pertanyaan keamanan (data privat)
  PenggunaRepository     -> menyimpan akun (nama, PIN, pertanyaan) ke tabel `pengguna`
  EksporCSV              -> pembuat file laporan
  DompetKuApp            -> menyatukan semua objek & mendaftarkan rute Flask
"""
import csv, io, os, re, threading, webbrowser
from abc import ABC, abstractmethod
from datetime import date
from functools import wraps

import mysql.connector
from flask import Flask, Response, jsonify, request, send_file, session
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
DB_CONFIG = {'host': 'localhost', 'user': 'root', 'password': '', 'database': 'db_keuangan_pribadi'}


def rp(n):
    """Format rupiah gaya Indonesia: 1500000 -> 'Rp 1.500.000'."""
    return "Rp " + f"{round(n):,}".replace(",", ".")


def tgl_id(iso):
    """'2026-11-25' -> '25-11-2026' (tanggal-bulan-tahun)."""
    return date.fromisoformat(iso).strftime("%d-%m-%Y")



# =====================================================================
# 1. DATABASE  (enkapsulasi: konfigurasi disimpan privat)
# =====================================================================
class Database:
    """Mengurus koneksi MySQL. Kelas lain cukup memanggil execute()."""

    def __init__(self, config):
        self.__config = dict(config)          # atribut privat

    @property
    def nama(self):
        return self.__config["database"]

    def _connect(self):
        return mysql.connector.connect(**self.__config)

    def execute(self, sql, params=(), tulis=False):
        """SELECT -> list baris. INSERT/UPDATE/DELETE (tulis=True) -> jumlah baris terpengaruh."""
        con = self._connect()
        try:
            cur = con.cursor()
            cur.execute(sql, params)
            if tulis:
                con.commit()
                return cur.rowcount
            return cur.fetchall()
        finally:
            con.close()

    def cek_koneksi(self):
        try:
            self._connect().close()
            return True, "Terhubung ke Database ✅"
        except Exception as e:
            return False, f"Gagal Terhubung: {e}"

    def _ada(self, sql, params):
        return bool(self.execute(sql, params)[0][0])

    def kolom_ada(self, tabel, kolom):
        return self._ada("SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s "
                         "AND TABLE_NAME=%s AND COLUMN_NAME=%s", (self.nama, tabel, kolom))

    def unik_ada(self, tabel, kolom):
        return self._ada("SELECT COUNT(*) FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=%s "
                         "AND TABLE_NAME=%s AND COLUMN_NAME=%s AND NON_UNIQUE=0", (self.nama, tabel, kolom))

    def _coba(self, sql):
        try:
            self.execute(sql, tulis=True)
        except Exception as e:
            print("Peringatan saat menyiapkan tabel:", e)

    def siapkan_tabel(self):
        """Membuat tabel bila belum ada, lalu menyesuaikan tabel versi lama (aman dijalankan berulang)."""
        self._coba("""CREATE TABLE IF NOT EXISTS pengguna (
            id INT AUTO_INCREMENT PRIMARY KEY,
            nama VARCHAR(100) NOT NULL UNIQUE,
            pin_hash VARCHAR(255) NOT NULL,
            pertanyaan VARCHAR(255) NOT NULL,
            jawaban_hash VARCHAR(255) NOT NULL)""")
        self._coba("""CREATE TABLE IF NOT EXISTS transaksi (
            id_transaksi INT AUTO_INCREMENT PRIMARY KEY,
            id_pengguna INT NOT NULL DEFAULT 1,
            jenis_transaksi VARCHAR(20) NOT NULL,
            kategori VARCHAR(100) NOT NULL,
            nominal DECIMAL(15,2) NOT NULL,
            tanggal DATE NOT NULL,
            keterangan VARCHAR(255) DEFAULT '')""")
        self._coba("""CREATE TABLE IF NOT EXISTS tabungan (
            id_tabungan INT AUTO_INCREMENT PRIMARY KEY,
            id_pengguna INT NOT NULL DEFAULT 1,
            jenis VARCHAR(10) NOT NULL,
            nominal DECIMAL(15,2) NOT NULL,
            tanggal DATE NOT NULL,
            keterangan VARCHAR(255) DEFAULT '')""")
        self._coba("""CREATE TABLE IF NOT EXISTS target_tabungan (
            id INT PRIMARY KEY,
            nama VARCHAR(80) NOT NULL DEFAULT '',
            nominal DECIMAL(15,2) NOT NULL)""")
        self._migrasi()

    def _migrasi(self):
        """Tabel versi lama (satu pengguna) dibuat mendukung banyak akun.
        Data lama otomatis menjadi milik akun dengan id 1 (akun pertama)."""
        try:
            for tabel in ("transaksi", "tabungan"):
                if not self.kolom_ada(tabel, "id_pengguna"):
                    self._coba(f"ALTER TABLE {tabel} ADD COLUMN id_pengguna INT NOT NULL DEFAULT 1")
            if self.kolom_ada("transaksi", "metode_bayar"):          # metode pembayaran sudah tidak dipakai
                self._coba("ALTER TABLE transaksi DROP COLUMN metode_bayar")
            self._coba("ALTER TABLE target_tabungan MODIFY id INT NOT NULL")   # id target = id pemilik
            self._coba("ALTER TABLE pengguna MODIFY id INT NOT NULL AUTO_INCREMENT")
            if not self.unik_ada("pengguna", "nama"):
                self._coba("ALTER TABLE pengguna ADD UNIQUE KEY uq_pengguna_nama (nama)")
        except Exception as e:
            print("Peringatan saat migrasi tabel:", e)


# =====================================================================
# 2. MODEL  (pewarisan + enkapsulasi + polimorfisme)
# =====================================================================
class Catatan(ABC):
    """Induk abstrak semua catatan uang. Menyimpan data & aturan yang sama."""

    def __init__(self, nominal, tanggal=None, keterangan="", id_=None):
        self.id = id_
        self.nominal = nominal                        # lewat setter -> divalidasi
        try:
            self.tanggal = date.fromisoformat(str(tanggal)[:10]).isoformat() if tanggal else date.today().isoformat()
        except ValueError:
            raise ValueError("Tanggal tidak valid! Gunakan format tanggal-bulan-tahun, contoh 25-11-2026.")
        self.keterangan = str(keterangan or "").strip()

    @property
    def nominal(self):
        return self._nominal

    @nominal.setter
    def nominal(self, nilai):
        try:
            n = float(str(nilai).strip())
        except ValueError:
            raise ValueError("Nominal harus berupa angka!")
        self._cek_nominal(n)                          # polimorfisme: aturan tiap turunan berbeda
        self._nominal = n

    def _cek_nominal(self, n):
        """Aturan dasar: bebas. Turunan boleh menimpa (override)."""

    @abstractmethod
    def ke_dict(self):
        """Bentuk JSON untuk dikirim ke browser."""

    @abstractmethod
    def ke_baris_csv(self):
        """Satu baris untuk file export."""


class Transaksi(Catatan):
    JENIS = ("Pemasukan", "Pengeluaran")

    def __init__(self, jenis, kategori, nominal, tanggal=None, keterangan="", id_=None):
        kategori = str(kategori or "").strip()
        if not kategori or not str(nominal).strip():
            raise ValueError("Kategori dan Nominal wajib diisi!")
        super().__init__(nominal, tanggal, keterangan, id_)
        if jenis not in self.JENIS:
            jenis = "Pengeluaran"
        self.jenis, self.kategori = jenis, kategori

    @property
    def efek(self):
        """Pengaruh ke saldo utama: pemasukan menambah, pengeluaran mengurangi."""
        return self.nominal if self.jenis == "Pemasukan" else -self.nominal

    @classmethod
    def dari_json(cls, d):
        return cls(d.get("jenis", "Pengeluaran"), d.get("kategori", ""), d.get("nominal", ""),
                   d.get("tanggal"), d.get("keterangan", ""))

    @classmethod
    def dari_baris(cls, r):
        return cls(r[1], r[2], r[3], r[4], r[5], id_=r[0])

    def ke_params(self):
        return (self.jenis, self.kategori, self.nominal, self.keterangan, self.tanggal)

    def ke_dict(self):
        return dict(id=self.id, jenis=self.jenis, kategori=self.kategori, nominal=self.nominal,
                    tanggal=self.tanggal, keterangan=self.keterangan)

    def ke_baris_csv(self):
        return [self.id, self.jenis, self.kategori, f"{self.nominal:.2f}", tgl_id(self.tanggal), self.keterangan]


class Tabungan(Catatan):
    JENIS = ("Setor", "Tarik")

    def __init__(self, jenis, nominal, tanggal=None, keterangan="", id_=None):
        if jenis not in self.JENIS:
            raise ValueError("Jenis harus Setor atau Tarik!")
        if not str(nominal).strip():
            raise ValueError("Nominal wajib diisi!")
        super().__init__(nominal, tanggal, keterangan, id_)
        self.jenis = jenis

    def _cek_nominal(self, n):                        # override: tabungan harus > 0
        if n <= 0:
            raise ValueError("Nominal harus lebih dari 0!")

    @property
    def efek(self):
        """Pengaruh ke saldo: setor menambah, tarik mengurangi."""
        return self.nominal if self.jenis == "Setor" else -self.nominal

    @property
    def efek_utama(self):
        """Pengaruh ke SALDO UTAMA: menabung (setor) mengurangi, menarik tabungan menambah."""
        return self.nominal if self.jenis == "Tarik" else -self.nominal

    @classmethod
    def dari_json(cls, d):
        return cls(d.get("jenis", "Setor"), d.get("nominal", ""), d.get("tanggal"), d.get("keterangan", ""))

    @classmethod
    def dari_baris(cls, r):
        return cls(r[1], r[2], r[3], r[4], id_=r[0])

    def ke_dict(self):
        return dict(id=self.id, jenis=self.jenis, nominal=self.nominal,
                    tanggal=self.tanggal, keterangan=self.keterangan)

    def ke_baris_csv(self):
        return [self.id, self.jenis, f"{self.nominal:.2f}", tgl_id(self.tanggal), self.keterangan]


class TargetTabungan:
    """Satu target menabung aktif (nama + nominal)."""

    def __init__(self, nama, nominal):
        try:
            n = float(str(nominal).strip())
        except ValueError:
            raise ValueError("Target harus berupa angka!")
        if not (0 < n < 1e13):                        # juga menolak NaN / tak hingga
            raise ValueError("Target harus lebih dari 0 dan wajar jumlahnya!")
        self.nama, self.nominal = str(nama or "").strip()[:80], n


# =====================================================================
# 3. REPOSITORY  (abstraksi + CRUD ke database)
# =====================================================================
class SaldoUtama:
    """Saldo utama = pemasukan - pengeluaran - setoran tabungan + penarikan tabungan.
    Dipakai transaksi & tabungan untuk memastikan saldo tidak pernah menjadi minus."""

    def __init__(self, db, uid):
        self._db, self._uid = db, uid

    def hitung(self, kecuali_trx=None, kecuali_tab=None):
        """'kecuali_*' = id catatan yang diabaikan (untuk simulasi ubah/hapus)."""
        sql_t, par_t = ("SELECT COALESCE(SUM(CASE WHEN jenis_transaksi='Pemasukan' THEN nominal ELSE -nominal END),0) "
                        "FROM transaksi WHERE id_pengguna=%s"), [self._uid]
        if kecuali_trx is not None:
            sql_t += " AND id_transaksi<>%s"
            par_t.append(kecuali_trx)
        sql_b, par_b = "SELECT COALESCE(SUM(CASE WHEN jenis='Tarik' THEN nominal ELSE -nominal END),0) FROM tabungan WHERE id_pengguna=%s", [self._uid]
        if kecuali_tab is not None:
            sql_b += " AND id_tabungan<>%s"
            par_b.append(kecuali_tab)
        return float(self._db.execute(sql_t, tuple(par_t))[0][0]) + float(self._db.execute(sql_b, tuple(par_b))[0][0])

    @staticmethod
    def pastikan(baru, lama, pesan):
        """Tolak bila saldo jadi minus DAN lebih buruk dari sebelumnya."""
        if baru < 0 and baru < lama:
            raise ValueError(pesan)


class Repository(ABC):
    """Kontrak CRUD. Tiap tabel wajib mengisi TABEL, KUNCI, dan 3 method abstrak.
    `uid` = id pengguna yang sedang login, sehingga setiap akun hanya melihat datanya sendiri."""
    TABEL = ""
    KUNCI = ""

    def __init__(self, db, uid=None):
        self._db = db                                 # komposisi: repository "punya" Database
        self._uid = uid

    @abstractmethod
    def semua(self): ...

    @abstractmethod
    def tambah(self, obj): ...

    @abstractmethod
    def ubah(self, id_, obj): ...

    def hapus(self, id_):                             # DELETE dipakai bersama (hanya milik pengguna ini)
        return self._db.execute(f"DELETE FROM {self.TABEL} WHERE {self.KUNCI}=%s AND id_pengguna=%s",
                                (id_, self._uid), tulis=True)


class TransaksiRepository(Repository):
    TABEL, KUNCI = "transaksi", "id_transaksi"
    KOLOM = "id_transaksi, jenis_transaksi, kategori, nominal, tanggal, keterangan"

    def __init__(self, db, uid=None):
        super().__init__(db, uid)
        self._saldo = SaldoUtama(db, uid)

    def _cek_saldo(self, t, kecuali=None):
        lama = self._saldo.hitung()
        baru = self._saldo.hitung(kecuali_trx=kecuali) + t.efek
        if kecuali is None:
            pesan = (f"Saldo tidak cukup! Saldo utama kamu {rp(lama)}, "
                     f"sedangkan pengeluaran yang dimasukkan {rp(t.nominal)}.")
        else:
            pesan = f"Saldo tidak cukup! Perubahan ini membuat saldo utama menjadi {rp(baru)}."
        SaldoUtama.pastikan(baru, lama, pesan)

    def semua(self):                                  # READ
        rows = self._db.execute(f"SELECT {self.KOLOM} FROM transaksi WHERE id_pengguna=%s "
                                "ORDER BY tanggal ASC, id_transaksi ASC", (self._uid,))
        return [Transaksi.dari_baris(r) for r in rows]

    def tambah(self, t):                              # CREATE
        self._cek_saldo(t)                            # pengeluaran > saldo -> ditolak
        return self._db.execute(
            "INSERT INTO transaksi (id_pengguna, jenis_transaksi, kategori, nominal, keterangan, "
            "tanggal) VALUES (%s,%s,%s,%s,%s,%s)", (self._uid,) + t.ke_params(), tulis=True)

    def ubah(self, id_, t):                           # UPDATE
        self._cek_saldo(t, kecuali=id_)
        return self._db.execute(
            "UPDATE transaksi SET jenis_transaksi=%s, kategori=%s, nominal=%s, "
            "keterangan=%s, tanggal=%s WHERE id_transaksi=%s AND id_pengguna=%s",
            t.ke_params() + (id_, self._uid), tulis=True)

    def hapus(self, id_):                             # menghapus pemasukan tidak boleh membuat saldo minus
        SaldoUtama.pastikan(self._saldo.hitung(kecuali_trx=id_), self._saldo.hitung(),
                            "Tidak bisa dihapus: saldo utama akan menjadi minus.")
        return super().hapus(id_)


class TabunganRepository(Repository):
    TABEL, KUNCI = "tabungan", "id_tabungan"
    KOLOM = "id_tabungan, jenis, nominal, tanggal, keterangan"

    def __init__(self, db, uid=None):
        super().__init__(db, uid)
        self._utama = SaldoUtama(db, uid)

    def semua(self):
        rows = self._db.execute(f"SELECT {self.KOLOM} FROM tabungan WHERE id_pengguna=%s "
                                "ORDER BY tanggal ASC, id_tabungan ASC", (self._uid,))
        return [Tabungan.dari_baris(r) for r in rows]

    def saldo(self, kecuali=None):
        """Saldo tabungan; 'kecuali' = id yang diabaikan (untuk simulasi ubah/hapus)."""
        return sum(t.efek for t in self.semua() if kecuali is None or t.id != kecuali)

    def tambah(self, t):
        if self.saldo() + t.efek < 0:
            raise ValueError("Saldo tabungan tidak cukup untuk penarikan ini!")
        lama = self._utama.hitung()                   # setor memakai uang dari saldo utama
        SaldoUtama.pastikan(lama + t.efek_utama, lama,
                            f"Saldo tidak cukup untuk menabung! Saldo utama kamu {rp(lama)}, "
                            f"sedangkan setoran {rp(t.nominal)}.")
        return self._db.execute(
            "INSERT INTO tabungan (id_pengguna, jenis, nominal, tanggal, keterangan) VALUES (%s,%s,%s,%s,%s)",
            (self._uid, t.jenis, t.nominal, t.tanggal, t.keterangan), tulis=True)

    def ubah(self, id_, t):
        if self.saldo(kecuali=id_) + t.efek < 0:
            raise ValueError("Perubahan ini membuat saldo tabungan menjadi minus!")
        SaldoUtama.pastikan(self._utama.hitung(kecuali_tab=id_) + t.efek_utama, self._utama.hitung(),
                            "Perubahan ini membuat saldo utama menjadi minus!")
        return self._db.execute(
            "UPDATE tabungan SET jenis=%s, nominal=%s, tanggal=%s, keterangan=%s "
            "WHERE id_tabungan=%s AND id_pengguna=%s",
            (t.jenis, t.nominal, t.tanggal, t.keterangan, id_, self._uid), tulis=True)

    def hapus(self, id_):                             # override: tambah aturan saldo, lalu pakai induk
        if self.saldo(kecuali=id_) < 0:
            raise ValueError("Tidak bisa dihapus: saldo tabungan akan menjadi minus.")
        SaldoUtama.pastikan(self._utama.hitung(kecuali_tab=id_), self._utama.hitung(),
                            "Tidak bisa dihapus: saldo utama akan menjadi minus.")
        return super().hapus(id_)


class TargetRepository(Repository):
    """Satu target per akun; kolom `id` pada tabel target = id pemilik akun."""
    TABEL, KUNCI = "target_tabungan", "id"

    def semua(self):
        rows = self._db.execute("SELECT nama, nominal FROM target_tabungan WHERE id=%s", (self._uid,))
        return [TargetTabungan(r[0], r[1]) for r in rows]

    def ambil(self):
        data = self.semua()
        return data[0] if data else None

    def tambah(self, t):                              # simpan target (insert atau timpa)
        return self._db.execute(
            "INSERT INTO target_tabungan (id, nama, nominal) VALUES (%s, %s, %s) "
            "ON DUPLICATE KEY UPDATE nama=VALUES(nama), nominal=VALUES(nominal)",
            (self._uid, t.nama, t.nominal), tulis=True)

    def ubah(self, id_, t):
        return self.tambah(t)

    def hapus(self, id_=None):
        return self._db.execute("DELETE FROM target_tabungan WHERE id=%s", (self._uid,), tulis=True)


# =====================================================================
# 4. PENGGUNA & EKSPOR
# =====================================================================
class Pengguna:
    """Akun: nama + PIN + pertanyaan keamanan. PIN dan jawaban disimpan privat (hash)."""

    def __init__(self, nama, pin_hash, pertanyaan, jawaban_hash, id_=None):
        self.id = id_
        self.__pin_hash = pin_hash
        self.__jawaban_hash = jawaban_hash
        self.pertanyaan = pertanyaan
        self.nama = nama                              # lewat setter -> divalidasi

    @staticmethod
    def _cek_format_pin(pin):
        if not re.fullmatch(r"\d{4}", str(pin).strip()):
            raise ValueError("PIN harus berupa 4 angka!")

    @classmethod
    def baru(cls, nama, pin, pertanyaan, jawaban):
        """Membuat akun dari PIN/jawaban biasa; keduanya langsung di-hash."""
        cls._cek_format_pin(pin)
        pertanyaan, jawaban = str(pertanyaan or "").strip(), str(jawaban or "").strip()
        if not pertanyaan or not jawaban:
            raise ValueError("Pertanyaan dan jawaban keamanan wajib diisi!")
        return cls(nama, generate_password_hash(str(pin).strip()), pertanyaan[:255],
                   generate_password_hash(jawaban.lower()))

    @property
    def nama(self):
        return self._nama

    @nama.setter
    def nama(self, nilai):
        nilai = str(nilai or "").strip()
        if not nilai:
            raise ValueError("Nama tidak boleh kosong!")
        self._nama = nilai[:100]

    @property
    def pin_hash(self):
        return self.__pin_hash

    @property
    def jawaban_hash(self):
        return self.__jawaban_hash

    def cek_pin(self, pin):
        return check_password_hash(self.__pin_hash, str(pin).strip())

    def cek_jawaban(self, jawab):
        return check_password_hash(self.__jawaban_hash, str(jawab).strip().lower())

    def ganti_pin(self, pin_baru):
        self._cek_format_pin(pin_baru)
        self.__pin_hash = generate_password_hash(str(pin_baru).strip())


class PenggunaRepository(Repository):
    """CRUD tabel `pengguna`: mendaftar akun, mencari akun, mengubah nama/PIN."""
    TABEL, KUNCI = "pengguna", "id"
    KOLOM = "id, nama, pin_hash, pertanyaan, jawaban_hash"

    @staticmethod
    def _dari_baris(r):
        return Pengguna(r[1], r[2], r[3], r[4], id_=r[0])

    def semua(self):
        return [self._dari_baris(r) for r in self._db.execute(f"SELECT {self.KOLOM} FROM pengguna ORDER BY id")]

    def cari_id(self, id_):
        rows = self._db.execute(f"SELECT {self.KOLOM} FROM pengguna WHERE id=%s", (id_,))
        return self._dari_baris(rows[0]) if rows else None

    def cari_nama(self, nama):
        rows = self._db.execute(f"SELECT {self.KOLOM} FROM pengguna WHERE nama=%s", (str(nama).strip(),))
        return self._dari_baris(rows[0]) if rows else None

    def tambah(self, p):                              # daftar akun baru
        if self.cari_nama(p.nama):
            raise ValueError("Nama pengguna sudah dipakai!")
        return self._db.execute("INSERT INTO pengguna (nama, pin_hash, pertanyaan, jawaban_hash) "
                                "VALUES (%s, %s, %s, %s)",
                                (p.nama, p.pin_hash, p.pertanyaan, p.jawaban_hash), tulis=True)

    def ubah(self, id_, p):
        lain = self.cari_nama(p.nama)
        if lain and lain.id != id_:
            raise ValueError("Nama pengguna sudah dipakai!")
        return self._db.execute("UPDATE pengguna SET nama=%s, pin_hash=%s, pertanyaan=%s, jawaban_hash=%s "
                                "WHERE id=%s", (p.nama, p.pin_hash, p.pertanyaan, p.jawaban_hash, id_), tulis=True)

    def hapus(self, id_):
        return self._db.execute("DELETE FROM pengguna WHERE id=%s", (id_,), tulis=True)


class EksporCSV:
    """Membuat respons unduhan CSV (pemisah ';' agar rapi di Excel Indonesia)."""

    def __init__(self, nama_file, header):
        self.nama_file, self.header = nama_file, header

    def buat(self, daftar_objek):
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=';')
        w.writerow(self.header)
        w.writerows(o.ke_baris_csv() for o in daftar_objek)   # polimorfisme: tiap objek tahu barisnya
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename={self.nama_file}"})


# =====================================================================
# 5. APLIKASI  (menyatukan objek + rute)
# =====================================================================
class DompetKuApp:
    def __init__(self):
        self.flask = Flask(__name__)
        self.flask.secret_key = "dompetku-rahasia-ganti-ini"
        self.db = Database(DB_CONFIG)
        self.akun = PenggunaRepository(self.db)
        self.flask.register_error_handler(ValueError, lambda e: (jsonify(pesan=str(e)), 400))
        self.flask.register_error_handler(Exception, self._error_umum)
        self._daftarkan_rute()

    # ---------- infrastruktur ----------
    @staticmethod
    def _error_umum(e):
        if isinstance(e, HTTPException):
            return e
        return jsonify(pesan=f"Error Database: {e}"), 500

    @staticmethod
    def _json():
        return request.get_json(silent=True) or {}

    @staticmethod
    def _lindungi(fungsi):
        @wraps(fungsi)
        def pembungkus(*a, **k):
            if not session.get("uid"):
                return jsonify(pesan="Silakan masuk dulu."), 401
            return fungsi(*a, **k)
        return pembungkus

    # repository milik akun yang sedang login (data tiap akun terpisah)
    def _trx(self):
        return TransaksiRepository(self.db, session["uid"])

    def _tab(self):
        return TabunganRepository(self.db, session["uid"])

    def _tgt(self):
        return TargetRepository(self.db, session["uid"])

    def _pengguna(self):
        u = self.akun.cari_id(session["uid"])
        if not u:
            session.clear()
            raise ValueError("Akun tidak ditemukan, silakan masuk lagi.")
        return u

    def _rute(self, path, fungsi, metode, login=True):
        handler = self._lindungi(fungsi) if login else fungsi
        self.flask.add_url_rule(path, endpoint=fungsi.__name__, view_func=handler, methods=metode)

    def _daftarkan_rute(self):
        r = self._rute
        r("/", self.beranda, ["GET"], login=False)
        r("/api/me", self.profil, ["GET"], login=False)
        r("/api/register", self.daftar_akun, ["POST"], login=False)
        r("/api/login", self.masuk, ["POST"], login=False)
        r("/api/logout", self.keluar, ["POST"], login=False)
        r("/api/pertanyaan", self.pertanyaan, ["GET"], login=False)
        r("/api/lupa", self.lupa_pin, ["POST"], login=False)
        r("/api/status", self.status, ["GET"], login=False)
        r("/api/nama", self.ganti_nama, ["POST"])
        r("/api/transaksi", self.daftar_transaksi, ["GET"])
        r("/api/transaksi", self.tambah_transaksi, ["POST"])
        r("/api/transaksi/<int:id_>", self.ubah_transaksi, ["PUT"])
        r("/api/transaksi/<int:id_>", self.hapus_transaksi, ["DELETE"])
        r("/api/export", self.export_transaksi, ["GET"])
        r("/api/tabungan", self.daftar_tabungan, ["GET"])
        r("/api/tabungan", self.tambah_tabungan, ["POST"])
        r("/api/tabungan/export", self.export_tabungan, ["GET"])
        r("/api/tabungan/<int:id_>", self.ubah_tabungan, ["PUT"])
        r("/api/tabungan/<int:id_>", self.hapus_tabungan, ["DELETE"])
        r("/api/target", self.baca_target, ["GET"])
        r("/api/target", self.atur_target, ["POST"])
        r("/api/target", self.hapus_target, ["DELETE"])

    # ---------- halaman, akun, PIN ----------
    def beranda(self):
        session.clear()   # setiap halaman dibuka/di-refresh, wajib masuk lagi
        resp = send_file(os.path.join(BASE, "templates", "index.html"), max_age=0)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def profil(self):
        if not session.get("uid"):
            return jsonify(login=False)
        u = self._pengguna()
        return jsonify(login=True, nama=u.nama, tanya=u.pertanyaan)

    def daftar_akun(self):
        d = self._json()
        self.akun.tambah(Pengguna.baru(d.get("nama", ""), d.get("pin", ""),
                                       d.get("pertanyaan", ""), d.get("jawaban", "")))
        return jsonify(ok=True)

    def masuk(self):
        d = self._json()
        u = self.akun.cari_nama(d.get("nama", ""))
        if u and u.cek_pin(d.get("pin", "")):
            session.clear()
            session["uid"] = u.id
            return jsonify(ok=True)
        return jsonify(pesan="Nama pengguna atau PIN salah!"), 401

    def keluar(self):
        session.clear()
        return jsonify(ok=True)

    def pertanyaan(self):
        u = self.akun.cari_nama(request.args.get("nama", ""))
        if not u:
            raise ValueError("Nama pengguna tidak ditemukan!")
        return jsonify(tanya=u.pertanyaan)

    def lupa_pin(self):
        d = self._json()
        u = self.akun.cari_nama(d.get("nama", ""))
        if not u or not u.cek_jawaban(d.get("jawab", "")):
            raise ValueError("Jawaban pertanyaan keamanan salah!")
        if "pin_baru" in d:                           # tahap 2: ganti PIN lalu simpan ke database
            u.ganti_pin(d["pin_baru"])
            self.akun.ubah(u.id, u)
        return jsonify(ok=True)

    def ganti_nama(self):
        u = self._pengguna()
        u.nama = self._json().get("nama", "")
        self.akun.ubah(u.id, u)                       # simpan ke database
        return jsonify(ok=True, nama=u.nama)

    def status(self):
        ok, teks = self.db.cek_koneksi()
        return jsonify(ok=ok, teks=teks, db=self.db.nama)

    # ---------- transaksi (CRUD) ----------
    def daftar_transaksi(self):
        return jsonify(data=[t.ke_dict() for t in self._trx().semua()])

    def tambah_transaksi(self):
        self._trx().tambah(Transaksi.dari_json(self._json()))
        return jsonify(ok=True)

    def ubah_transaksi(self, id_):
        self._trx().ubah(id_, Transaksi.dari_json(self._json()))
        return jsonify(ok=True)

    def hapus_transaksi(self, id_):
        self._trx().hapus(id_)
        return jsonify(ok=True)

    def export_transaksi(self):
        return EksporCSV("laporan_keuangan.csv",
                         ["ID", "Jenis Transaksi", "Kategori", "Nominal", "Tanggal", "Keterangan"]
                         ).buat(self._trx().semua())

    # ---------- tabungan (CRUD) ----------
    def daftar_tabungan(self):
        return jsonify(data=[t.ke_dict() for t in self._tab().semua()])

    def tambah_tabungan(self):
        self._tab().tambah(Tabungan.dari_json(self._json()))
        return jsonify(ok=True)

    def ubah_tabungan(self, id_):
        self._tab().ubah(id_, Tabungan.dari_json(self._json()))
        return jsonify(ok=True)

    def hapus_tabungan(self, id_):
        self._tab().hapus(id_)
        return jsonify(ok=True)

    def export_tabungan(self):
        return EksporCSV("laporan_tabungan.csv", ["ID", "Jenis", "Nominal", "Tanggal", "Keterangan"]
                         ).buat(self._tab().semua())

    # ---------- target tabungan ----------
    def baca_target(self):
        t = self._tgt().ambil()
        return jsonify(nama=t.nama if t else "", nominal=t.nominal if t else 0)

    def atur_target(self):
        d = self._json()
        t = TargetTabungan(d.get("nama", ""), d.get("nominal", ""))
        self._tgt().tambah(t)
        return jsonify(ok=True, nama=t.nama, nominal=t.nominal)

    def hapus_target(self):
        self._tgt().hapus()
        return jsonify(ok=True)

    # ---------- jalankan ----------
    def jalankan(self):
        print("Menyajikan HTML dari:", os.path.join(BASE, "templates", "index.html"))
        self.db.siapkan_tabel()
        threading.Timer(1.2, lambda: webbrowser.open("http://127.0.0.1:5000")).start()
        self.flask.run(host="127.0.0.1", port=5000)


if __name__ == "__main__":
    DompetKuApp().jalankan()