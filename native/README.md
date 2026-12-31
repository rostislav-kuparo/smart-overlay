# tinyasr.dll

Движок распознавания [TinyASR](https://github.com/dkaraush/tinyasr) (Apache 2.0) с простым C-интерфейсом для
`smart_overlay/tinyasr.py`. Готовый файл лежит в `smart_overlay/assets/tinyasr.dll`: для работы программы и для релиза
Rust не нужен.

Пересобрать (Rust и MSVC Build Tools), когда меняется `native/tinyasr/src/lib.rs` или версия движка:

```powershell
.venv\Scripts\python.exe native\build.py
```

Исходники движка скачиваются по закреплённому коммиту (`COMMIT` в `build.py`) и сверяются по хэшу. Новый движок может
не читать старые файлы модели — вместе с ним проверить `TINY_REVISION` в `smart_overlay/models.py`.
