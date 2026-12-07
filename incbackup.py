#!/usr/bin/env python3
"""incbackup - backup incremental de carpetas desde la terminal.

Copia solo los archivos nuevos o modificados desde una carpeta de origen a un
destino. Tiene dos modos:

* mirror (por defecto): el destino es un espejo del origen que se actualiza
  en cada ejecucion. Con --delete se eliminan del destino los archivos que ya
  no existen en el origen.
* snapshot (--snapshot): cada ejecucion crea una carpeta con fecha dentro del
  destino. Los archivos que no cambiaron respecto a la snapshot anterior se
  enlazan con hard links (no ocupan espacio extra); solo se copian los nuevos
  o modificados.

Solo usa la libreria estandar de Python (3.8+).
"""

import argparse
import fnmatch
import hashlib
import logging
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterator, List, Optional, Sequence, Tuple

__version__ = "1.0.0"

log = logging.getLogger("incbackup")

# Tolerancia al comparar fechas de modificacion (FAT/exFAT guardan 2 s).
MTIME_TOLERANCE = 2.0
SNAPSHOT_FORMAT = "%Y-%m-%d_%H%M%S"
SNAPSHOT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}(?:_\d+)?$")
PARTIAL_SUFFIX = ".partial"
CHUNK_SIZE = 1024 * 1024


class BackupError(Exception):
    """Error que impide realizar el backup."""


@dataclass
class Stats:
    new: int = 0
    updated: int = 0
    unchanged: int = 0
    linked: int = 0
    deleted: int = 0
    pruned: int = 0
    skipped: int = 0
    bytes_copied: int = 0
    errors: List[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [
            "nuevos: %d" % self.new,
            "modificados: %d" % self.updated,
            "sin cambios: %d" % self.unchanged,
        ]
        if self.linked:
            parts.append("enlazados: %d" % self.linked)
        if self.deleted:
            parts.append("eliminados: %d" % self.deleted)
        if self.pruned:
            parts.append("snapshots borradas: %d" % self.pruned)
        if self.skipped:
            parts.append("omitidos: %d" % self.skipped)
        parts.append("copiado: %s" % human_size(self.bytes_copied))
        parts.append("errores: %d" % len(self.errors))
        return ", ".join(parts)


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024 or unit == "TB":
            if unit == "B":
                return "%d %s" % (num, unit)
            return "%.1f %s" % (num, unit)
        num /= 1024.0
    return "%.1f TB" % num  # pragma: no cover


def is_excluded(rel_path: str, patterns: Sequence[str]) -> bool:
    """True si la ruta relativa (con '/') coincide con algun patron.

    Cada patron se compara con la ruta completa y con cada componente, de modo
    que '*.tmp' o 'node_modules' funcionan a cualquier profundidad.
    """
    if not patterns:
        return False
    parts = rel_path.split("/")
    for pattern in patterns:
        pattern = pattern.replace("\\", "/").strip("/")
        if fnmatch.fnmatch(rel_path, pattern):
            return True
        if any(fnmatch.fnmatch(part, pattern) for part in parts):
            return True
    return False


def iter_files(root: Path, excludes: Sequence[str], stats: Optional[Stats] = None) -> Iterator[str]:
    """Recorre root y devuelve rutas relativas (con '/') de archivos regulares.

    No sigue enlaces simbolicos; los cuenta como omitidos.
    """

    def on_error(err: OSError) -> None:
        msg = "No se pudo leer %s: %s" % (err.filename, err.strerror)
        log.warning(msg)
        if stats is not None:
            stats.errors.append(msg)

    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir + "/"
        kept = []
        for name in sorted(dirnames):
            full = Path(dirpath, name)
            if is_excluded(rel_dir + name, excludes):
                continue
            if full.is_symlink():
                log.debug("Omitido enlace simbolico: %s", rel_dir + name)
                if stats is not None:
                    stats.skipped += 1
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            rel = rel_dir + name
            if is_excluded(rel, excludes):
                continue
            full = Path(dirpath, name)
            if full.is_symlink() or not full.is_file():
                log.debug("Omitido (no es archivo regular): %s", rel)
                if stats is not None:
                    stats.skipped += 1
                continue
            yield rel


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


def is_same(src: Path, ref: Path, checksum: bool = False) -> bool:
    """Compara src con ref por tamano y fecha (o por hash con checksum)."""
    try:
        s_st = src.stat()
        r_st = ref.stat()
    except FileNotFoundError:
        return False
    if s_st.st_size != r_st.st_size:
        return False
    if checksum:
        return file_hash(src) == file_hash(ref)
    return abs(s_st.st_mtime - r_st.st_mtime) <= MTIME_TOLERANCE


def copy_file(src: Path, dst: Path) -> int:
    """Copia src a dst de forma atomica (archivo temporal + rename)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".incbackup-tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return dst.stat().st_size


def validate_paths(source: Path, dest: Path) -> None:
    if not source.exists():
        raise BackupError("El origen no existe: %s" % source)
    if not source.is_dir():
        raise BackupError("El origen no es una carpeta: %s" % source)
    if dest.exists() and not dest.is_dir():
        raise BackupError("El destino existe y no es una carpeta: %s" % dest)
    src_r = source.resolve()
    dst_r = dest.resolve()
    if src_r == dst_r:
        raise BackupError("El origen y el destino son la misma carpeta.")
    if src_r in dst_r.parents:
        raise BackupError("El destino no puede estar dentro del origen.")
    if dst_r in src_r.parents:
        raise BackupError("El origen no puede estar dentro del destino.")


def backup_mirror(
    source: Path,
    dest: Path,
    excludes: Sequence[str] = (),
    checksum: bool = False,
    delete: bool = False,
    dry_run: bool = False,
) -> Stats:
    """Actualiza dest como espejo de source copiando solo lo que cambio."""
    validate_paths(source, dest)
    stats = Stats()
    seen = set()
    for rel in iter_files(source, excludes, stats):
        seen.add(rel)
        src = source / rel
        dst = dest / rel
        existed = dst.exists()
        try:
            if existed and is_same(src, dst, checksum):
                stats.unchanged += 1
                continue
            action = "ACTUALIZAR" if existed else "NUEVO"
            log.info("%s %s", action, rel)
            if dry_run:
                size = src.stat().st_size
            else:
                size = copy_file(src, dst)
            stats.bytes_copied += size
            if existed:
                stats.updated += 1
            else:
                stats.new += 1
        except OSError as exc:
            msg = "Error copiando %s: %s" % (rel, exc)
            log.error(msg)
            stats.errors.append(msg)

    if delete and dest.exists():
        _delete_extraneous(dest, seen, excludes, dry_run, stats)
    return stats


def _delete_extraneous(dest: Path, keep: set, excludes: Sequence[str], dry_run: bool, stats: Stats) -> None:
    for rel in list(iter_files(dest, excludes)):
        if rel in keep:
            continue
        log.info("ELIMINAR %s", rel)
        if not dry_run:
            try:
                (dest / rel).unlink()
            except OSError as exc:
                msg = "Error eliminando %s: %s" % (rel, exc)
                log.error(msg)
                stats.errors.append(msg)
                continue
        stats.deleted += 1
    if dry_run:
        return
    # Elimina carpetas vacias (de abajo hacia arriba), nunca el propio destino.
    for dirpath, _dirnames, _filenames in os.walk(dest, topdown=False):
        path = Path(dirpath)
        if path == dest:
            continue
        rel = path.relative_to(dest).as_posix()
        if is_excluded(rel, excludes):
            continue
        try:
            path.rmdir()
        except OSError:
            pass


def list_snapshots(dest_root: Path) -> List[Path]:
    """Snapshots completas dentro de dest_root, de la mas antigua a la mas nueva."""
    if not dest_root.is_dir():
        return []
    snaps = [p for p in dest_root.iterdir() if p.is_dir() and SNAPSHOT_RE.match(p.name)]
    return sorted(snaps, key=lambda p: p.name)


def _new_snapshot_name(dest_root: Path, now: Optional[datetime] = None) -> str:
    base = (now or datetime.now()).strftime(SNAPSHOT_FORMAT)
    name = base
    counter = 1
    while (dest_root / name).exists() or (dest_root / (name + PARTIAL_SUFFIX)).exists():
        name = "%s_%d" % (base, counter)
        counter += 1
    return name


def _link_or_copy(ref: Path, dst: Path) -> bool:
    """Crea un hard link a ref en dst. Devuelve False si tuvo que copiar."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(ref, dst)
        return True
    except OSError:
        shutil.copy2(ref, dst)
        return False


def backup_snapshot(
    source: Path,
    dest_root: Path,
    excludes: Sequence[str] = (),
    checksum: bool = False,
    dry_run: bool = False,
    keep: Optional[int] = None,
    now: Optional[datetime] = None,
) -> Tuple[Stats, Optional[Path]]:
    """Crea una nueva snapshot en dest_root reutilizando la anterior.

    La snapshot se escribe primero como '<nombre>.partial' y se renombra al
    terminar, para que una ejecucion interrumpida no se use como referencia.
    """
    validate_paths(source, dest_root)
    stats = Stats()
    previous = list_snapshots(dest_root)
    reference = previous[-1] if previous else None
    if reference is not None:
        log.info("Snapshot de referencia: %s", reference.name)

    name = _new_snapshot_name(dest_root, now)
    final = dest_root / name
    work = dest_root / (name + PARTIAL_SUFFIX)
    if not dry_run:
        work.mkdir(parents=True)

    for rel in iter_files(source, excludes, stats):
        src = source / rel
        ref = reference / rel if reference is not None else None
        dst = work / rel
        try:
            if ref is not None and ref.is_file() and is_same(src, ref, checksum):
                stats.unchanged += 1
                if not dry_run:
                    if _link_or_copy(ref, dst):
                        stats.linked += 1
                continue
            existed = ref is not None and ref.exists()
            log.info("%s %s", "ACTUALIZAR" if existed else "NUEVO", rel)
            size = src.stat().st_size if dry_run else copy_file(src, dst)
            stats.bytes_copied += size
            if existed:
                stats.updated += 1
            else:
                stats.new += 1
        except OSError as exc:
            msg = "Error procesando %s: %s" % (rel, exc)
            log.error(msg)
            stats.errors.append(msg)

    if dry_run:
        return stats, None

    os.replace(work, final)
    log.info("Snapshot creada: %s", final.name)

    if keep is not None:
        stats.pruned += prune_snapshots(dest_root, keep)
    return stats, final


def prune_snapshots(dest_root: Path, keep: int) -> int:
    """Borra las snapshots mas antiguas dejando solo las 'keep' mas nuevas."""
    if keep < 1:
        raise BackupError("--keep debe ser 1 o mayor.")
    snaps = list_snapshots(dest_root)
    removed = 0
    for snap in snaps[: max(0, len(snaps) - keep)]:
        log.info("Eliminando snapshot antigua: %s", snap.name)
        shutil.rmtree(snap)
        removed += 1
    return removed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="incbackup",
        description="Backup incremental: copia solo lo nuevo o modificado a otra carpeta o unidad.",
        epilog=(
            "Ejemplos:\n"
            "  incbackup.py ~/Documentos /media/usb/backup\n"
            "  incbackup.py src dst --delete --exclude '*.tmp' --exclude node_modules\n"
            "  incbackup.py src dst --snapshot --keep 7\n"
            "  incbackup.py src dst --dry-run -v"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("source", type=Path, help="carpeta de origen")
    parser.add_argument("dest", type=Path, help="carpeta de destino (se crea si no existe)")
    parser.add_argument(
        "-e", "--exclude", action="append", default=[], metavar="PATRON",
        help="patron glob a excluir (repetible), ej. '*.log' o 'node_modules'",
    )
    parser.add_argument(
        "-c", "--checksum", action="store_true",
        help="compara por hash SHA-256 en lugar de tamano y fecha (mas lento)",
    )
    parser.add_argument(
        "-d", "--delete", action="store_true",
        help="modo mirror: elimina del destino lo que ya no existe en el origen",
    )
    parser.add_argument(
        "-s", "--snapshot", action="store_true",
        help="crea una snapshot con fecha usando hard links para lo que no cambio",
    )
    parser.add_argument(
        "-k", "--keep", type=int, metavar="N",
        help="con --snapshot: conserva solo las N snapshots mas recientes",
    )
    parser.add_argument(
        "-n", "--dry-run", action="store_true",
        help="muestra lo que haria sin copiar ni borrar nada",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("-v", "--verbose", action="store_true", help="muestra mas detalle")
    verbosity.add_argument("-q", "--quiet", action="store_true", help="solo muestra errores")
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    level = logging.INFO
    if args.verbose:
        level = logging.DEBUG
    elif args.quiet:
        level = logging.ERROR
    logging.basicConfig(level=level, format="%(message)s", stream=sys.stdout)

    if args.keep is not None and not args.snapshot:
        parser.error("--keep solo se puede usar junto con --snapshot")
    if args.delete and args.snapshot:
        parser.error("--delete no tiene sentido con --snapshot (cada snapshot ya es completa)")
    if args.keep is not None and args.keep < 1:
        parser.error("--keep debe ser 1 o mayor")

    source = args.source.expanduser()
    dest = args.dest.expanduser()
    prefix = "[simulacion] " if args.dry_run else ""
    try:
        if args.snapshot:
            stats, _snap = backup_snapshot(
                source, dest, args.exclude, args.checksum, args.dry_run, args.keep
            )
        else:
            stats = backup_mirror(
                source, dest, args.exclude, args.checksum, args.delete, args.dry_run
            )
    except BackupError as exc:
        print("Error: %s" % exc, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrumpido por el usuario.", file=sys.stderr)
        return 130

    if not args.quiet:
        print("%sResumen -> %s" % (prefix, stats.summary()))
    return 1 if stats.errors else 0


if __name__ == "__main__":
    sys.exit(main())
