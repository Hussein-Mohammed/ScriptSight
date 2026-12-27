# ScriptSight
ScriptSight is a software tool that can be used to explore and sort collections of document-page images using their AI-generated ‘computational visual catalogues’. Multiple visual attributes, such as text orientation, used writing implements (pencil versus ink), and text colour, can be filtered concurrently to isolate pages matching the specified criteria. Matching pages can be previewed as thumbnails with optional overlays indicating detected text regions, and saved as organised, date-stamped folders for review or further processing.

This repository contains the source code of ScriptSight: https://www.fdr.uni-hamburg.de/record/17616, and the structure description of used JSON files.

In the following link, you can find a test sample of the computational visual catalogue (CVC), along with 30 test images of notebook pages from Rainer Maria Rilke, from the Deutsche Literaturarchiv Marbach (DLA), A:Rilke-Archiv Gernsbach. Computational Visual Catalogue: https://www.fdr.uni-hamburg.de/record/17614.

## Installation

ScriptSight needs Python 3.9 or newer.

```
pip install -r requirements.txt
python scriptsight.py
```

## Folder structure

- **JSON Folder**: one JSON file per notebook, e.g. `Notebook_01.json`.
- **Images Root**: one folder per JSON file, with the same name, e.g. `Notebook_01/`. An image can have another
  extension than in the JSON file (`.jpg`, `.png`, `.jpeg`, `.tif`, `.tiff`, `.bmp` or `.webp`).
- **Output Folder**: *Save results* creates a folder here, named after the selection and the date, e.g.
  `ink_hor_red_conf-0.5_size-0.0_pred_31.12.2025`. Images keep their names. Only if the same image name
  occurs more than once is the notebook added in front, e.g. `Notebook_01_page_0001.jpg`.

The word polygons (`segmentation`) must be in pixels of the image files. A resized copy of the images would show the
overlays in the wrong place.

## Word size

*Min. word size* compares the area of each word with the typical (median) word on the same page. For example, 0.5 means
at least half its area, and 2 at least twice its area. Pages without a matching word of this size are not shown. Image
resolution and page size have no influence, because words are only compared within their page.

## Configuration

ScriptSight stores its settings in `config.json`, next to the script or executable. If that folder is read-only,
`ScriptSight` in the user's home folder is used instead. These settings can only be changed in the file, while
ScriptSight is closed:

| Setting | Meaning |
| --- | --- |
| `show_tool_labels` | Set to `false` to hide the writing-tool labels (e.g. pencil, ink) in previews and saved overlays. |
| `lab_c_grey`, `lab_l_black`, `lab_l_white` | Thresholds that separate black, grey and white from the other text colours. |
| `basic_colors` | Text colours offered for selection: `black`, `grey`, `white`, `red`, `green`, `blue`. |
| `cache_folder` | Where thumbnails are kept if *Enable cache* is ticked. The default folder, `.thumb_cache`, can be deleted at any time. |
