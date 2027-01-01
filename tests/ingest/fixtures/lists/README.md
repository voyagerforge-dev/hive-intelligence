Synthetic numbered lists with tracked paragraph removals. No client content.

For each case:
- <case>.docx          source file with the tracked changes (input to hive-ingest)
- <case>.marked.docx   the copy that hiveingest.document.tracked.mark() made of it at commit b59cb63
- <case>.docling.json  the real DoclingDocument that docling-serve 1.41.0 (Docling 2.155.0)
                       returned for the marked copy, with the upload settings of hive-ingest

Cases and what Word shows with all changes accepted:
- deleted-item                 a list item deleted with its paragraph mark; Word: "1. Kept one.", "2. Last one."
- deleted-item-with-pPrChange  the same, and the removed paragraph holds a pPrChange with a numPr; Word: the same
- joined-item                  an item keeps its text and loses its paragraph mark; Word: "1. Kept one.",
                               "2. Alpha Beta.", "3. Last one." (known older limit: the reader gives
                               "Last one." the number 4)
