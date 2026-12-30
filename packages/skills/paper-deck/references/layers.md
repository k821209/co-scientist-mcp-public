# Layered pictures — a scene built from see-through layers

A generated picture is normally one opaque rectangle. Asked with a transparent
background (`generate_image`, its `background` argument — drawn by the Gemini
image model people call nano-banana, 나노바나나) it is a cut-out, and
several cut-outs drawn against one base plate stack into a scene whose parts
are separate objects on the slide. This file is when that is worth it, how to
make the layers so they sit on each other, and what to check. The tool's own
description carries the arguments and the reply; it is not repeated here.

## When it earns its cost

Each layer is one image of the plan's monthly allowance, so a three-layer
scene costs three. Use layers when the separation does work:

- **A build-up over consecutive slides.** Slide 1 shows the plate, slide 2 the
  plate and the first layer, slide 3 adds the next. The audience watches one
  scene grow instead of three different pictures, and it works in the PDF,
  where an animation would not.
- **One base, one thing changed.** Two conditions on the same plate — swap a
  single layer between two slides and everything else is pixel-identical.
- **A cut-out on the slide's own ground.** One see-through picture beside the
  text, with no white rectangle round it on a tinted or dark theme.
- **Parts that need labels.** Labels are drawn in slide code over the stack
  (below), so each can be edited in PowerPoint and none is baked into a
  picture.

Not for a data plot (that is an analysis run), not for a paper figure
(`h.image_figure`), and not when a single picture says it. The candidates are
marked in the outline with the other image decisions (§4.5) and put to the
user there with the number of pictures they cost; generate after their yes,
and show ONE finished scene before generating the rest (§4.9).

## Making the layers

1. **The base plate first** — an ordinary opaque picture holding only what
   never changes (the ground, the container, the axis of the scene). Ask for
   it at "3:2" (or "1:1", "2:3"): the plate and its layers come from two
   different models, and those are the shapes both really draw. A plate asked
   at "16:9" comes back 3:2.
2. **Each layer against the plate**: the plate as `input_image`, the
   transparent `background`, the same `aspect_ratio`, and a prompt that names
   ONLY what this layer holds and says the framing is the reference's and
   nothing else is drawn. The plate is a reference here, not something being
   edited. A layer asked at another shape than the plate's real pixels is
   refused before it is drawn, with the shape to ask for. To fill a 16:9 box
   with a 3:2 scene, stack with `fit="cover"`: every layer is cropped alike.
3. **No words in any layer.** The image model's lettering is the first thing
   to go wrong and the last thing a person can fix.
4. **Read `transparency` in each reply** before going on. Its `verdict` is
   measured on the picture that came back: anything but "ok" is not a layer —
   generate it again, do not place it.
5. **Then look at the stack** (`preview_slide`, and `/visual-review` for the
   deck). A layer can be perfectly see-through and still sit a few percent off
   the plate; nothing measures registration for you.

## Placing them

`h.image_layers` takes the assets bottom first and puts them in one box; it
returns the rectangle the pictures actually took, so place labels from that,
not from the box you asked for. `h.image_asset` places a single asset and
keeps it see-through. Both find an asset by the filename or id
`generate_image` stored it under — the paper's assets first, then the
project's (`list_assets`).

```python
left, top, w_, h_ = g.cell(col=1, span=8, row=1, row_span=5)
l, t, w, hh = h.image_layers(slide, ["plate.png", "roots.png", "fungi.png"],
                             left=left, top=top, width=w_, height=h_)
h.text(slide, "arbuscular mycorrhiza", palette=palette, fonts=fonts,
       left=l + int(w * 0.62), top=t + int(hh * 0.70),
       width=int(w * 0.34), height=Pt(28), size_pt=14)
```

A build-up is the same call with a shorter list on the earlier slides.

The export refuses, as a code error on that slide, a stack whose pictures are
not one shape and a layer above the bottom that has nothing see-through — it
would cover everything under it.

`h.image_path`, `h.image_region` and `h.image_figure` still flatten a
see-through picture onto white unless called with `keep_alpha=True`.

## What one real scene showed (2026-12-30)

A soil plate from the ordinary model and a layer of three rice plants drawn
against it came back registered: crowns on the soil line, roots inside the
soil band. About half a minute a layer; each is a 6–8 MB picture before the
deck brings it down. One scene is not a rate — look at every stack.

## What has not been checked

- **Keynote.** Every other picture in a deck is flattened to an opaque JPEG
  because Keynote once refused python-pptx files with transparent PNGs in
  them. These helpers keep the PNG. PowerPoint's file opens in LibreOffice and
  renders to PDF correctly; Keynote was not tried. Say so when handing over a
  deck with layers to someone who presents from Keynote.
- **Motion.** The layers are still. Nothing here animates them.
