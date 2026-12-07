# incremental-backup

Backup incremental desde la terminal: copia **solo los archivos nuevos o modificados** de una carpeta a otra carpeta o unidad (disco externo, USB, NAS montado...). Escrito en Python con la librería estándar, sin dependencias.

## Características

- **Modo mirror** (por defecto): el destino es un espejo del origen que se actualiza en cada ejecución.
  - `--delete` elimina del destino lo que ya no existe en el origen (y las carpetas que queden vacías).
- **Modo snapshot** (`--snapshot`): cada ejecución crea una carpeta con fecha (`2026-01-31_183000`). Los archivos que no cambiaron se enlazan con *hard links* a la snapshot anterior, así que cada snapshot parece completa pero solo ocupa el espacio de lo que cambió.
  - `--keep N` conserva solo las N snapshots más recientes.
  - Las snapshots se escriben como `<fecha>.partial` y se renombran al terminar: una ejecución interrumpida nunca se usa como referencia.
- Detección de cambios por **tamaño + fecha de modificación** (rápido) o por **hash SHA-256** con `--checksum`.
- Exclusiones con patrones glob (`--exclude '*.tmp' --exclude node_modules`).
- `--dry-run` para ver qué haría sin tocar nada.
- Copias atómicas (archivo temporal + renombrado) y conservación de fechas.
- Protecciones: rechaza origen y destino iguales o anidados; no sigue enlaces simbólicos.

## Requisitos

- Python 3.8 o superior. Sin dependencias externas.
- Para que las snapshots usen hard links, el destino debe estar en un sistema de archivos que los soporte (NTFS, ext4, APFS...). En FAT/exFAT se copian los archivos normalmente.

## Instalación

```bash
git clone https://github.com/h1p4/incremental-backup.git
cd incremental-backup
python incbackup.py --help
```

## Uso

```text
python incbackup.py ORIGEN DESTINO [opciones]

  -e, --exclude PATRON  patrón glob a excluir (repetible)
  -c, --checksum        compara por hash SHA-256 en vez de tamaño y fecha
  -d, --delete          modo mirror: borra del destino lo que ya no está en el origen
  -s, --snapshot        crea una snapshot con fecha (hard links para lo que no cambió)
  -k, --keep N          con --snapshot: conserva solo las N más recientes
  -n, --dry-run         simula sin copiar ni borrar
  -v, --verbose / -q, --quiet
  --version
```

### Ejemplos

Espejo de tus documentos en un disco externo:

```bash
python incbackup.py ~/Documentos /media/TU_USUARIO/DiscoExterno/backup-docs
```

En Windows:

```powershell
python incbackup.py "C:\Users\TU_USUARIO\Documents" "E:\backup-docs" --delete
```

Ignorar dependencias y temporales, y ver antes qué pasaría:

```bash
python incbackup.py ~/proyectos /mnt/backup/proyectos --exclude node_modules --exclude .venv --exclude '*.tmp' --dry-run
```

Snapshots diarias conservando una semana:

```bash
python incbackup.py ~/Documentos /mnt/backup/snapshots --snapshot --keep 7
```

Salida de ejemplo:

```text
NUEVO informe.docx
ACTUALIZAR notas/ideas.md
Resumen -> nuevos: 1, modificados: 1, sin cambios: 248, copiado: 2.3 MB, errores: 0
```

### Códigos de salida

| Código | Significado |
|-------:|-------------|
| 0 | Backup completado sin errores |
| 1 | Backup completado, pero algún archivo dio error (se muestra en la salida) |
| 2 | Argumentos inválidos o rutas no válidas |
| 130 | Interrumpido con Ctrl+C |

### Programarlo

- **Linux/macOS (cron)**: `0 21 * * * python3 /ruta/incbackup.py /home/TU_USUARIO/Documentos /mnt/backup --snapshot --keep 14 -q`
- **Windows**: crea una tarea en el *Programador de tareas* que ejecute `python C:\ruta\incbackup.py ORIGEN DESTINO -q`.

## Tests

Los tests usan solo directorios temporales (no tocan tus carpetas reales):

```bash
python -m unittest discover -s tests -v
```

## Licencia

[MIT](LICENSE)
