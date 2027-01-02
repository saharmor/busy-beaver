#include "ds.h"

#include <algorithm>
#include <cmath>

#include "fonts_inter.h"
#include "logos.h"
#include "ui_kit.h"

namespace {
lgfx::VLWfont faces[8];
lgfx::PointerWrapper sources[8];
bool loaded = false;

M5Canvas& g() { return ui::kit::canvas(); }

uint32_t mix(uint32_t fg, uint32_t bg, uint32_t a) {
  const auto ch = [&](int shift) { return ((((fg >> shift) & 0xFF) * a + ((bg >> shift) & 0xFF) * (255 - a)) / 255) << shift; };
  return ch(16) | ch(8) | ch(0);
}
}  // namespace

void ds::begin() {
  if (loaded) return;
  const uint8_t* data[8] = {inter::kLargeTitle, inter::kButton, inter::kTitle, inter::kBody,
                            inter::kHeadline, inter::kSubhead, inter::kCaption, inter::kFootnote};
  const size_t sizes[8] = {inter::kLargeTitleSize, inter::kButtonSize, inter::kTitleSize, inter::kBodySize,
                           inter::kHeadlineSize, inter::kSubheadSize, inter::kCaptionSize, inter::kFootnoteSize};
  for (int i = 0; i < 8; ++i) {
    sources[i].set(data[i], sizes[i]);
    faces[i].loadFont(&sources[i]);
  }
  loaded = true;
}

void ds::font(Type type) {
  begin();
  g().setFont(&faces[static_cast<int>(type)]);
  g().setTextSize(1);
}

int ds::width(Type type, const String& text) {
  font(type);
  return g().textWidth(text);
}

namespace {
// A nested run (or the mic cup) must leave its parent's clip intact.
struct Clip {
  int32_t x, y, w, h;
  Clip() { g().getClipRect(&x, &y, &w, &h); }
  ~Clip() { g().setClipRect(x, y, w, h); }
  bool within(int left, int top, int width, int height) {
    const int l = std::max<int>(x, left), t = std::max<int>(y, top);
    const int r = std::min<int>(x + w, left + width), b = std::min<int>(y + h, top + height);
    if (r <= l || b <= t) return false;
    g().setClipRect(l, t, r - l, b - t);
    return true;
  }
};

size_t nextChar(const String& s, size_t i) {
  while (++i < s.length() && (s[i] & 0xc0) == 0x80) {}
  return i;
}

// Dec 16: the first overflow rests from its first frame. Only one label moves at once.
struct Slide {
  String text;
  int room = 0;
  uint32_t elapsed = 0;
};
Slide slide;
int active = 0, runs = 0;
bool paused = false;

// Dec 16: a paused marquee (including during Order) used to allocate a prefix for every character.
// Borrow a fitting label directly. The scratch line lasts only until the next fit.
const String& fit(ds::Type type, const String& text, int room) {
  ds::font(type);
  if (g().textWidth(text) <= room) return text;
  static String run;
  run.remove(0);
  const int left = room - g().textWidth("...");
  if (left < 0) return run;
  const size_t end = g().textLength(text.c_str(), left + 1);
  size_t word = end;
  while (word && text[word] != ' ') --word;
  const size_t count = word ? word : end;
  run.reserve(count + 3);
  for (size_t i = 0; i < count; ++i) run += text[i];
  run.trim();
  run += "...";
  return run;
}
}  // namespace

int ds::baseline(Type type, int cy) {
  constexpr int offsets[] = {9, 8, 6, 6, 6, 5, 5, 4};
  return cy + offsets[static_cast<int>(type)];
}

void ds::line(Type type, uint32_t color, const String& value, int x, int cy, int room, textdatum_t datum, uint32_t bg) {
  text(type, color, value, x, baseline(type, cy), room, datum, bg);
}

void ds::text(Type type, uint32_t color, const String& text, int x, int y, int maxWidth, textdatum_t datum, uint32_t bg) {
  if (text.isEmpty() || maxWidth <= 0) return;
  const int left = x - ((datum & top_center) ? maxWidth / 2 : (datum & top_right) ? maxWidth : 0);
  Clip clip;
  if (!clip.within(left, 0, maxWidth, kH)) return;
  const String& run = fit(type, text, maxWidth);
  g().setTextColor(color, bg);
  g().setTextDatum(datum);
  g().drawString(run, x, y);
}

void ds::motion(uint32_t now, bool pause) {
  static uint32_t last = now;
  if (!paused && !pause && !still) slide.elapsed += now - last;
  if (active >= runs) active = 0;
  if (!runs && !paused) slide = {};
  runs = 0;
  paused = pause;
  last = now;
}

bool ds::marquee(Type type, uint32_t color, const String& text, int x, int y, int maxWidth, textdatum_t datum,
                 uint32_t bg, uint32_t now) {
  if (text.isEmpty() || maxWidth <= 0) return false;
  const int over = width(type, text) - maxWidth;
  const bool mine = over > 0 && runs++ == active;
  if (mine && (slide.text != text || slide.room != maxWidth)) slide = {text, maxWidth, 0};
  const uint32_t travel = over > 0 ? (over * 60u) : 0;  // 2.5 px per 150 ms
  if (mine && !paused && !still && slide.elapsed >= 2500 + travel) {
    ++active;
    slide = {};
  }
  if (!mine || still || paused || slide.elapsed < 1500) {
    ds::text(type, color, text, x, y, maxWidth, datum, bg);
    return mine && !paused && !still;
  }
  Clip clip;
  if (!clip.within(x, 0, maxWidth, kH)) return false;
  const int shift = std::min<int>(over, (slide.elapsed - 1500) / 60);
  g().setTextColor(color, bg);
  g().setTextDatum(datum);
  g().drawString(text, x - shift, y);
  return true;
}

bool ds::still = false;

ds::Line ds::nextLine(Type type, const String& text, int width, size_t start) {
  font(type);
  // textLength stops at >=. Use the same inclusive width as the renderer.
  const size_t fit = g().textLength(text.c_str() + start, width + 1);
  const size_t limit = fit ? start + fit : nextChar(text, start);
  size_t end = start, space = start;
  while (end < limit && text[end] != '\n') {
    if (text[end] == ' ') space = end;
    ++end;
  }
  if (end < text.length() && text[end] != '\n' && text[end] != ' ' && space > start) end = space;
  return {start, end};
}

std::vector<ds::Line> ds::wrap(Type type, const String& text, int width, bool balance, size_t limit) {
  std::vector<Line> lines;
  if (width <= 0) return lines;
  size_t start = 0;
  while (start < text.length() && lines.size() < limit) {
    lines.push_back(nextLine(type, text, width, start));
    start = lines.back().next(text);
  }
  if (balance && start == text.length() && lines.size() == 2 && text.indexOf('\n') < 0) {
    int best = width + 1;
    for (int at = text.indexOf(' '); at > 0; at = text.indexOf(' ', at + 1)) {
      const String a = text.substring(0, at), b = text.substring(at + 1);
      const int aw = g().textWidth(a), bw = g().textWidth(b);
      if (aw > width || bw > width) continue;
      // Keep an article with its noun, and a complete short sentence on its own line.
      const int score = abs(aw - bw) + (a.endsWith(" the") || a.endsWith(" a") ? 64 : 0)
                        - (strchr(".?!", text[at - 1]) ? width : 0);
      if (score < best) {
        lines[0].end = at;
        lines[1].start = at + 1;
        best = score;
      }
    }
  }
  return lines;
}

void ds::chevron(int x, int y, bool down, uint32_t color) {
  if (down) g().fillTriangle(x, y, x + 10, y, x + 5, y + 6, color);
  else g().fillTriangle(x, y + 6, x + 10, y + 6, x + 5, y, color);
}

void ds::group(int x, int y, int w, int h, uint32_t color) { g().fillRoundRect(x, y, w, h, 16, color); }

void ds::separator(int x, int y, int w) { g().drawFastHLine(x, y, w, kSep); }

void ds::mic(int axis, int cy, bool hero, uint32_t color, uint32_t bg) {
  const int x = axis - (hero ? 20 : 10), y = cy - (hero ? 20 : 10);
  const int cup = y + (hero ? 18 : 9);
  {  // Dec 16: clip only the cup, so both shoulders get the same two pixels of daylight.
    Clip clip;
    if (clip.within(x, cup, hero ? 41 : 21, hero ? 14 : 7)) {
      g().fillCircle(axis, cup, hero ? 13 : 6, color);
      g().fillCircle(axis, cup, hero ? 10 : 4, bg);
    }
  }
  if (hero) {
    g().fillRoundRect(x + 15, y + 3, 11, 21, 5, color);
    g().fillRect(x + 19, y + 30, 3, 7, color);
    g().fillRoundRect(x + 12, y + 35, 17, 3, 1, color);
  } else {
    g().fillRoundRect(x + 8, y + 2, 5, 10, 2, color);
    g().fillRect(x + 9, y + 15, 3, 4, color);
    g().fillRoundRect(x + 6, y + 18, 9, 2, 1, color);
  }
}

void ds::pair(Type type, const String& label, int cx, int cy, int room, uint32_t color, uint32_t bg, bool plus) {
  const String& run = fit(type, label, room - 20);
  const int left = cx - (20 + width(type, run)) / 2;
  if (plus) {
    g().fillRect(left, cy - 1, 13, 3, color);
    g().fillRect(left + 5, cy - 6, 3, 13, color);
  } else mic(left + 6, cy, false, color, bg);
  line(type, color, run, left + 20, cy, room - 20, baseline_left, bg);
}

namespace {
bool labelButton(const ui::Box& b, const String& label, uint32_t fill, uint32_t color, ds::Type type) {
  const int cx = b.x + b.width / 2, cy = b.y + b.height / 2;
  const bool two = b.height >= 40 && ds::width(type, label) > b.width - 12;
  const int r = b.height > 52 ? 16 : two ? 12 : b.height / 2;
  g().fillRoundRect(b.x, b.y, b.width, b.height, r, fill);
  if (!two) {
    ds::line(type, color, label, cx, cy, b.width - 12, baseline_center, fill);
    return false;
  }
  type = ds::Type::Subhead;
  // The cart's instructions stay the same across many frames while waiting for the total.
  static String last, first, second;
  static int room = 0;
  static bool overflow = false;
  if (room != b.width - 12 || last != label) {
    last = label;
    room = b.width - 12;
    const auto lines = ds::wrap(type, label, room, true, 2);
    overflow = !lines.empty() && lines.back().next(label) < label.length();
    first = lines.empty() ? String() : lines[0].get(label);
    second = lines.size() == 2 ? lines[1].get(label) : String();
  }
  if (overflow) {
    return ds::marquee(type, color, label, b.x + 6, ds::baseline(type, cy), b.width - 12, baseline_left, fill, millis());
  }
  ds::line(type, color, first, cx, second.isEmpty() ? cy : cy - 9, room, baseline_center, fill);
  if (!second.isEmpty()) ds::line(type, color, second, cx, cy + 9, room, baseline_center, fill);
  return false;
}
}  // namespace

void ds::button(const ui::Box& b, const String& label, uint32_t fill, uint32_t color, Type type) {
  labelButton(b, label, fill, color, type);
}

bool ds::control(const ui::Box& b, Control style, const String& label, bool down, bool disabled, bool microphone, Type type) {
  if (!b.width) return false;
  const bool primary = style == Control::Primary, quiet = style == Control::Quiet;
  const bool tint = style == Control::Voice || style == Control::Yes;
  const int cy = b.y + b.height / 2;
  if (primary) type = Type::Title;
  if (quiet || style == Control::Utility) type = Type::Subhead;
  disabled |= style == Control::Unavailable;
  uint32_t fill = primary ? kWater : quiet ? kBg : tint ? kVoice : kFill;
  uint32_t ink = primary ? kDeep : style == Control::Destructive ? kRed : tint ? kWater : kLabel;
  if (down) fill = primary ? kWaterDown : quiet ? kGroup : kSep;
  if (down && microphone) fill = primary ? kWaterDown : kWater, ink = kDeep;
  if (disabled) fill = quiet ? kBg : kGroup, ink = kLabel3;
  if (microphone) {
    g().fillRoundRect(b.x, b.y, b.width, b.height, b.height / 2, fill);
    pair(type, label, b.x + b.width / 2, cy, b.width - 12, ink, fill);
    return false;
  }
  if (style == Control::Utility) return labelButton({b.x + 4, cy - 16, b.width - 16, 32}, label, fill, ink, type);
  return labelButton(b, label, fill, ink, type);
}

void ds::spinner(int cx, int cy, int r, uint32_t frame, uint32_t color, uint32_t bg) {
  const int head = frame % 8;
  for (int k = 0; k < 8; ++k) {
    const float angle = k * 3.14159265f / 4.0f;
    const int behind = (head - k + 8) % 8;
    const uint32_t alpha = behind == 0 ? 255 : behind == 1 ? 170 : behind == 2 ? 110 : 60;
    g().fillCircle(cx + static_cast<int>(std::round(std::sin(angle) * r)), cy - static_cast<int>(std::round(std::cos(angle) * r)),
                   std::max(1, r / 4), mix(color, bg, alpha));
  }
}

void ds::ring(int cx, int cy, int r, int thickness, float left, uint32_t color, uint32_t track) {
  g().fillArc(cx, cy, r, r - thickness, 0, 360, track);
  if (left > 0.001f) {  // drains clockwise from the top
    const float end = 270.0f + 360.0f * left;
    g().fillArc(cx, cy, r, r - thickness, 270, end > 360 ? 360 : end, color);
    if (end > 360) g().fillArc(cx, cy, r, r - thickness, 0, end - 360, color);
  }
}

void ds::icon(Icon icon, int x, int y, int s, uint32_t c, uint32_t bg) {
  const float u = s / 24.0f;  // drawn on a 24-unit grid, like the icon sets it mimics
  const auto X = [&](float v) { return x + static_cast<int>(std::round(v * u)); };
  const auto Y = [&](float v) { return y + static_cast<int>(std::round(v * u)); };
  const float w = std::max(1.0f, 1.0f * u);  // stroke radius
  switch (icon) {
    case Icon::Moon:  // a crescent
      g().fillCircle(X(12), Y(12), static_cast<int>(9 * u), c);
      g().fillCircle(X(16.5f), Y(8), static_cast<int>(8 * u), bg);
      break;
    case Icon::Speaker:
    case Icon::Mute:
      g().fillRect(X(3), Y(9), static_cast<int>(4 * u), static_cast<int>(6 * u), c);
      g().fillTriangle(X(6), Y(12), X(12), Y(5), X(12), Y(19), c);
      if (icon == Icon::Speaker) {
        g().fillArc(X(12), Y(12), static_cast<int>(6 * u), static_cast<int>(4 * u), 315, 405, c);
        g().fillArc(X(12), Y(12), static_cast<int>(10 * u), static_cast<int>(8 * u), 315, 405, c);
      } else {
        g().drawWideLine(X(15.5f), Y(9), X(21), Y(15), w, c);
        g().drawWideLine(X(15.5f), Y(15), X(21), Y(9), w, c);
      }
      break;
    case Icon::Bell:  // a bell with a slash: alerts quiet
      g().fillArc(X(12), Y(11), static_cast<int>(7 * u), static_cast<int>(5.5f * u), 180, 360, c);
      g().drawWideLine(X(5.5f), Y(11), X(5.5f), Y(16), w, c);
      g().drawWideLine(X(18.5f), Y(11), X(18.5f), Y(16), w, c);
      g().drawWideLine(X(3.5f), Y(17), X(20.5f), Y(17), w, c);
      g().fillCircle(X(12), Y(20), static_cast<int>(1.6f * u), c);
      g().drawWideLine(X(3), Y(3), X(21), Y(21), w * 1.6f, bg);
      g().drawWideLine(X(3), Y(3), X(21), Y(21), w, c);
      break;
    case Icon::Chime:  // a plain bell: the beaver chimes instead of talking (Dec 15)
      g().fillArc(X(12), Y(11), static_cast<int>(7 * u), static_cast<int>(5.5f * u), 180, 360, c);
      g().drawWideLine(X(5.5f), Y(11), X(5.5f), Y(16), w, c);
      g().drawWideLine(X(18.5f), Y(11), X(18.5f), Y(16), w, c);
      g().drawWideLine(X(3.5f), Y(17), X(20.5f), Y(17), w, c);
      g().fillCircle(X(12), Y(20), static_cast<int>(1.6f * u), c);
      break;
    case Icon::List:  // three lines: what you missed
      for (int i = 0; i < 3; ++i) {
        g().fillCircle(X(4), Y(6 + 6 * i), static_cast<int>(1.4f * u), c);
        g().drawWideLine(X(8.5f), Y(6 + 6 * i), X(21), Y(6 + 6 * i), w, c);
      }
      break;
    case Icon::Gauge:  // a dial and its pointer: the limits
      g().fillArc(X(12), Y(15), static_cast<int>(10 * u), static_cast<int>(8.2f * u), 180, 360, c);
      g().drawWideLine(X(12), Y(15), X(17), Y(9.5f), w, c);
      g().fillCircle(X(12), Y(15), static_cast<int>(1.8f * u), c);
      break;
    case Icon::Home:  // a house: the beaver's own screen (Dec 15)
      g().drawWideLine(X(3), Y(11.5f), X(12), Y(3.5f), w, c);
      g().drawWideLine(X(12), Y(3.5f), X(21), Y(11.5f), w, c);
      g().drawWideLine(X(6), Y(10), X(6), Y(20), w, c);
      g().drawWideLine(X(18), Y(10), X(18), Y(20), w, c);
      g().drawWideLine(X(6), Y(20), X(18), Y(20), w, c);
      g().fillRect(X(10), Y(14), static_cast<int>(4 * u), static_cast<int>(6 * u), c);
      break;
    case Icon::VolumeLow:  // three rising bars, as many filled as the volume (Dec 15)
    case Icon::VolumeMid:
    case Icon::VolumeHigh: {
      const int lit = icon == Icon::VolumeLow ? 1 : icon == Icon::VolumeMid ? 2 : 3;
      for (int i = 0; i < 3; ++i) {
        const int bx = X(3 + 7 * i), top = Y(14 - 5 * i), width = static_cast<int>(4.5f * u), height = Y(21) - top;
        if (i < lit) g().fillRect(bx, top, width, height, c);
        else g().drawRect(bx, top, width, height, c);
      }
      break;
    }
    case Icon::Bag:  // a bag: order food
      g().drawRoundRect(X(4), Y(7), static_cast<int>(16 * u), static_cast<int>(14 * u), static_cast<int>(2.5f * u), c);
      g().drawRoundRect(X(4) + 1, Y(7) + 1, static_cast<int>(16 * u) - 2, static_cast<int>(14 * u) - 2, static_cast<int>(2 * u), c);
      g().fillArc(X(12), Y(8), static_cast<int>(4.5f * u), static_cast<int>(3 * u), 180, 360, c);
      break;
    case Icon::Check:
      g().drawWideLine(X(4), Y(12.5f), X(9.5f), Y(18), w * 1.4f, c);
      g().drawWideLine(X(9.5f), Y(18), X(20), Y(6.5f), w * 1.4f, c);
      break;
    case Icon::Cross:
      g().drawWideLine(X(6), Y(6), X(18), Y(18), w * 1.4f, c);
      g().drawWideLine(X(6), Y(18), X(18), Y(6), w * 1.4f, c);
      break;
  }
}

void ds::bar(int x, int y, int w, int h, int pct, uint32_t color) {
  g().fillRoundRect(x, y, w, h, h / 2, kSep);
  const int fill = w * std::clamp(pct, 0, 100) / 100;
  if (fill >= h) g().fillRoundRect(x, y, fill, h, h / 2, color);
  else if (pct > 0) g().fillRect(x, y, std::max(1, fill), h, color);
}

void ds::pageDots(int count, int current, int y, bool face, int center) {
  if (count < 2) return;
  const int gap = face ? 11 : 8;  // Dec 16: keep the lock scene's original spacing and radii.
  const int left = center - (count - 1) * gap / 2;
  for (int i = 0; i < count; ++i)
    g().fillCircle(left + i * gap, y, face || i == current ? 3 : 2, i == current ? kLabel : kLabel3);
}

void ds::grabber() { g().fillRoundRect(144, 4, 32, 4, 2, kLabel3); }

void ds::status(ui::RowState state, int cx, int cy, uint32_t frame, int size, uint32_t bg) {
  const int r = size / 2;
  switch (state) {
    case ui::RowState::Working: {
      const int start = (frame % 8) * 45;
      g().fillArc(cx, cy, r - 1, r - 3, start, start + 270, kWater);
      break;
    }
    case ui::RowState::Waiting:
      g().fillRoundRect(cx - 1, cy - r + 1, 3, size - 7, 1, kOrange);
      g().fillCircle(cx, cy + r - 2, 1, kOrange);
      break;
    case ui::RowState::Finished: icon(Icon::Check, cx - r, cy - r, size, kGreen, bg); break;
    case ui::RowState::Error: icon(Icon::Cross, cx - r, cy - r, size, kRed, bg); break;
  }
}

bool ds::reveal(Type type, uint32_t ink, const String& value, int x, int cy, int room, uint32_t bg, int lines, int step) {
  if (room <= 0 || value.isEmpty()) return false;
  size_t start = 0;
  while (lines-- > 1) {
    const Line run = nextLine(type, value, room, start);
    line(type, ink, run.get(value), x, cy, room, baseline_left, bg);
    cy += step;
    start = run.next(value);
    if (start >= value.length()) return false;
  }
  if (!start && value.indexOf('\n') < 0)
    return marquee(type, ink, value, x, baseline(type, cy), room, baseline_left, bg, millis());
  String tail = value.substring(start);
  tail.replace("\n", " ");
  return marquee(type, ink, tail, x, baseline(type, cy), room, baseline_left, bg, millis());
}

bool ds::logo(const char* name, int x, int y, int size, uint32_t bg) {
  const uint32_t* argb = !strcmp(name, "claude") ? kLogo_claude : !strcmp(name, "codex") ? kLogo_codex
                       : !strcmp(name, "devin") ? kLogo_devin : !strcmp(name, "openai") ? kLogo_openai
                       : !strcmp(name, "antigravity") ? kLogo_antigravity : nullptr;
  if (!argb) return false;
  for (int j = 0; j < size; ++j) {  // nearest sample of the 22 x 22 artwork
    for (int i = 0; i < size; ++i) {
      const uint32_t p = argb[(j * kLogoSize / size) * kLogoSize + i * kLogoSize / size];
      const uint32_t a = p >> 24;
      if (a >= 8) g().drawPixel(x + i, y + j, mix(p & 0xFFFFFF, bg, a));
    }
  }
  return true;
}

uint32_t ds::usageTone(ui::Tone tone, bool stale) {
  if (stale) return ds::kLabel3;
  switch (tone) {
    case ui::Tone::Good:  return ds::kGreen;
    case ui::Tone::Ahead: return ds::kOrange;
    case ui::Tone::Over:  return ds::kRed;
    case ui::Tone::Dim:   return ds::kLabel2;
    case ui::Tone::Normal: break;
  }
  return ds::kLabel;
}
