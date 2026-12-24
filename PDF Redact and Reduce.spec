# -*- mode: python ; coding: utf-8 -*-
# Tracked: the build's source of truth. Don't regenerate it with PyInstaller options.

a = Analysis(
    ['main.py'],
    # PyMuPDF imports its layout model (onnxruntime) if it can; the app never
    # uses it, and the frozen copy would crash for lack of its data files.
    excludes=['pymupdf.layout', 'pymupdf4llm', 'onnxruntime', 'tkinter'],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='PDF Redact and Reduce', console=False)
coll = COLLECT(exe, a.binaries, a.datas, name='PDF Redact and Reduce')
app = BUNDLE(
    coll,
    name='PDF Redact and Reduce.app',
    icon=None,
    bundle_identifier='ch.chatchavan.pdf-redact-and-reduce',
    info_plist={
        'NSHighResolutionCapable': True,
        # "Alternate": offered in Open With, without competing to be the default.
        'CFBundleDocumentTypes': [{
            'CFBundleTypeName': 'PDF document',
            'CFBundleTypeRole': 'Editor',
            'LSHandlerRank': 'Alternate',
            'LSItemContentTypes': ['com.adobe.pdf'],
        }],
    },
)
