# Manual test protocol

Covers what the automated tests cannot: the real window, mouse and trackpad, native dialogs, and how other PDF apps see the result. Tick what works; write what you saw next to what doesn't.

**Date:** ____  **App built from commit:** ____ (`git log -1 --oneline`)

## Preparation
- [ ] Copy the two sample decks (`07 - Understanding research papers (1).pdf`, `06 - Research methods.pdf`) to a scratch folder. **Test only on the copies**: part D overwrites one.
- [ ] Also have ready: one searchable scan, and one password-protected PDF (Preview → Export… → Encrypt makes one).
- [ ] Drag `dist/PDF Redact and Reduce.app` to `/Applications` and start it.

## A. Opening and moving around
- [ ] Each opens the PDF: drop on the window, drop on the Dock icon, ⌘O, Finder → Open With.
- [ ] Thumbnails fill in; clicking one, the arrows and ⌘←/⌘→ change the page.
- [ ] Pinch and ⌘-scroll zoom around the pointer; two-finger scrolling pans. Text gets sharp shortly after zooming in.
- [ ] Dark mode: icons, grey hints and the image list are readable.
- [ ] Password-protected PDF: a wrong password asks again, the right one opens it, Cancel leaves the window as it was.

## B. Redact
Use the Research methods deck.
- [ ] **Text (T):** clicking a word marks that word. Dragging across two lines marks what the blue highlight showed.
- [ ] **Area (R):** the rectangle follows the pointer.
- [ ] **Image (I):** hovering outlines an image; clicking marks it.
- [ ] **Marker:** set "Coloured box…" and pick a colour; set a label. The next mark uses both, earlier marks don't change.
- [ ] **Select (V):** click a mark; change its look (only that one changes); move and resize an area mark; ⌫ deletes it.
- [ ] Right-click a text mark → **Copy Text** → paste into a text editor: the marked words. The tool and the selection don't change.
- [ ] Typing the letters t, r, i, c, v in **Label** and **Find text** types them and does not switch tools; ⌫ there does not delete a mark.
- [ ] **Find (⌘F):** a word that occurs on several pages → Return → yellow matches → Mark all.
- [ ] ⌘Z / ⇧⌘Z step back and forward through all of this.
- [ ] **Show the result on this page** matches what you expect; switching it off brings the marks back.

## C. Crop
- [ ] **Crop (C):** drag a frame, adjust it by its handles, move it.
- [ ] ⌘-click three thumbnails → "Apply to … selected pages" → their labels say "cropped".
- [ ] "Remove crop" removes it from the selected pages.

## D. Saving and checking the result
- [ ] After the first mark, "Remove hidden data" and "Remove invisible text" are on. Untick one, add a mark: it stays off.
- [ ] Save a copy: the window stays usable, the status bar reports the sizes and "Checked: nothing is left…". The original's modification date has not changed.
- [ ] Save again: it asks before replacing the copy.
- [ ] **In Acrobat, open the copy:**
  - [ ] select all, copy, paste into a text editor: no redacted words
  - [ ] search for a redacted word: not found on the marked pages
  - [ ] Edit PDF → move a black box aside: nothing is underneath
  - [ ] Crop Pages → Set to Zero / remove white margins: nothing reappears outside the crop
- [ ] The copy also looks right in Preview and PDF Expert (box positions, labels, text beside a mark has not moved).
- [ ] Overwrite the original (on a copy!): it warns first; Cancel leaves the file alone; Save replaces it and the window reloads it.
- [ ] Change something and close the window: it asks before discarding. Quit with ⌘Q: does it ask too?

## E. Reduce size
- [ ] Clicking an image on the page selects it in the list and the other way round; ⌘-click adds images.
- [ ] **Select large**, then move the slider: "Reduced" and the sizes follow without long freezes.
- [ ] Both sides zoom and scroll together.
- [ ] Find the lowest value you would still accept:

| Image | Lowest acceptable value | Remarks |
|---|---|---|
| Photo (Research papers, p. 6) | | |
| Large photo (Research methods, p. 6) | | |
| McGrath diagram (Research methods, p. 22) | | |
| Page of the scan | | |

- [ ] "Back to original" restores the image and its size.
- [ ] Save: the real size is close to the estimate. Estimate ____ MB, real ____ MB.
- [ ] Page through the saved deck in Preview: no missing, dark or miscoloured images.

## F. Scan
- [ ] Mark a line with Area and save with "Remove invisible text" **off**: the rest can still be searched, the marked line cannot.
- [ ] The same with it **on**: nothing can be searched.

## Findings
| # | Step | What happened | Expected |
|---|---|---|---|
| | | | |
