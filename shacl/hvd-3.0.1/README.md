Official DCAT-AP HVD 3.0.1 SHACL shapes (SEMIC Recommendation, published 2026-10-30), vendored unchanged from
https://github.com/SEMICeu/DCAT-AP -- branch `gh-pages`, `releases/3.0.1-hvd/html/hvd-SHACL-{base,ranges,usagenotes,cv}.ttl`
(the site https://semiceu.github.io/DCAT-AP/releases/3.0.1-hvd/ may be unreachable from some networks; `gh api` works).
Replaced the 3.0.0 file `shacl/dcat-ap-hvd.shapes.ttl`. The four files are merged into one graph at import (see `_HVD_SHAPES_GRAPH` in app.py).
`cv` needs the controlled vocabularies in the data graph (the check merges them with `_augment_with_vocab`).
