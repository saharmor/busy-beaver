#include "ui.h"
#include "audio.h"

#include <M5Unified.h>
#include <algorithm>
#include <optional>

#include "ds.h"
#include "net.h"
#include "ui_kit.h"

namespace ui {
bool cartCut = false;
std::optional<uint32_t> shownCardId;
}  // namespace ui

#ifdef BEAVER_DEV_CONSOLE
namespace ui {
bool demo = false;
}  // namespace ui

namespace {
uint32_t tapMarkAt = 0;
int tapMarkX = 0, tapMarkY = 0;
constexpr uint32_t kTapMarkMs = 700;
}  // namespace

void ui::markTap(int x, int y) {
  tapMarkAt = millis() | 1;  // never 0: 0 means no ring
  tapMarkX = x;
  tapMarkY = y;
}

bool ui::tapMarkShown(uint32_t now) { return tapMarkAt && now - tapMarkAt < kTapMarkMs; }
#endif

namespace {
constexpr int kWidth = 320;
constexpr int kHeight = 240;
static_assert(ui::kBeaver.width * 48 == ui::kBeaver.height * 64, "The 64x48 artwork keeps its 4:3 shape");
constexpr uint32_t kFrameMs = 125;
constexpr uint32_t kBlinkFrames = 32;
constexpr uint32_t kDeltaMs = 1500, kListMs = 30000, kFedMs = 2000;
constexpr uint32_t kFedFlashMs = 250;
constexpr int kPatPeak = 7;
// The belly pat and its confetti play at half speed, twice as long, 6 s in all: at full speed it was over before you
// noticed it (Sahar, Dec 16). Its pose, confetti and "+1" run on the pat's own clock, still drawn every 125 ms.
// Sahar, Dec 16 again: 10 s, so 3.2 times slower than the art's own clock (written as tenths).
constexpr uint32_t kPatSlowX10 = 32;
constexpr uint32_t kPatMs = (24 + 1) * kFrameMs * kPatSlowX10 / 10;  // keep frame 24 on screen for one pose (Dec 15)
// A celebration waits for the beaver's own screen, as a card waits its turn, and is dropped only if it never comes.
constexpr uint32_t kPatWaitMs = 5 * 60 * 1000;
constexpr uint32_t kDimMs = 60000;
constexpr uint8_t kBrightness = 140;
constexpr uint8_t kDimBrightness = 22;

// Keep the logical pixel coordinates and colors in sync with web/app.js draw().
constexpr uint32_t kFur = 0x8A5A35;
constexpr uint32_t kDarkFur = 0x5B3A22;
constexpr uint32_t kBelly = 0xDDB98E;
constexpr uint32_t kTooth = 0xF6A23A;
constexpr uint32_t kDarkTooth = 0xE48A22;
constexpr uint32_t kNose = 0x2A1A12;
constexpr uint32_t kWhite = 0xFFF8EC;
constexpr uint32_t kLog = 0xA9743F;
constexpr uint32_t kDarkLog = 0x74491F;
constexpr uint32_t kLightLog = 0xC08A52;
M5Canvas canvas(&M5.Display);

enum class Layout { Other, Board, Face, List, MacAsleep };
Layout shownLayout = Layout::Other;  // hit-test the frame the finger landed on (Dec 15)
std::optional<uint32_t> usageStarted, usageDue;
constexpr ui::Box kLunch{0, 182, kWidth, 40};
// The caption ends at the meal row or, without a meal, just above the page dots.
constexpr ui::Box kMealArt{64, 0, 192, 144};
constexpr ui::Box kFullArt{48, 0, 232, 174};  // leave the perked ear clear of Fed
static_assert(kMealArt.width * 3 == kMealArt.height * 4 && kFullArt.width * 3 == kFullArt.height * 4);
bool shownLunch = false;
ui::Box shownBag{}, shownBagCaption{};
bool dimmed = false;
std::optional<uint32_t> restUntil;
bool previewChanged = false;
Mood forcedMood = Mood::Idle;
int32_t forcedDam = -1;
ui::Fed forcedFed;
String forcedLunch;
String forcedBagEta;
String forcedSuggestion;
int32_t damDelta = 0;

bool running(std::optional<uint32_t>& start, uint32_t now, uint32_t duration) {
  if (start && now - *start >= duration) start.reset();
  return start.has_value();
}

// A card or speech can own the screen for longer than the whole animation (Dec 15).
struct Effect {
  bool pending = false;
  std::optional<uint32_t> start;

  bool show(uint32_t now, uint32_t duration) {
    if (pending) {
      start = now;
      pending = false;
    }
    return running(start, now, duration);
  }
};
Effect biteEffect, deltaEffect, listWindow;

struct FedEffect : Effect {
  uint32_t queuedAt = 0;
  uint32_t tick = 0;   // 125 ms screen ticks since the pat began
  uint32_t age = 0;    // ms on the pat's own clock (kPatSlowX10 / 10 times slower than real time)
  uint32_t frame = 0;  // the pose, one per kFrameMs of the pat's clock
  int previousLit = -1;
  bool soundPending = false;

  int showFrame(uint32_t now) {
    if (pending && now - queuedAt > kPatWaitMs) *this = {};
    if (!show(now, kPatMs)) return -1;
    tick = (now - *start) / kFrameMs;
    age = tick * kFrameMs * 10 / kPatSlowX10;
    frame = age / kFrameMs;
    return frame;
  }
} fedEffect;

void queueFedBurst(int previousLit = -1) {
  fedEffect.queuedAt = millis();
  fedEffect.previousLit = previousLit;
  fedEffect.soundPending = true;
  fedEffect.pending = true;
}

void logChange(int32_t delta) {
  if (!delta) return;
  damDelta = delta;
  deltaEffect.pending = true;
}

}  // namespace

Mood ui::beaverMood(const char* name) {
  if (!strcmp(name, "resting")) return Mood::Resting;
  if (!strcmp(name, "busy")) return Mood::Busy;
  if (!strcmp(name, "perked")) return Mood::Perked;
  if (!strcmp(name, "hungry")) return Mood::Hungry;
  if (!strcmp(name, "panic")) return Mood::Panic;
  if (!strcmp(name, "fainted")) return Mood::Fainted;
  if (!strcmp(name, "asleep")) return Mood::Asleep;
  return Mood::Idle;
}

void ui::updateBeaver(const Beaver& before, const Beaver& after) {
  // Only compare two readings from this connection, even when the old animation was still playing (Dec 15).
  if (before.mood == Mood::Idle || after.mood == Mood::Idle) {
    biteEffect.pending = deltaEffect.pending = false;
    if (before.mood != after.mood) {
      biteEffect = {};
      deltaEffect = {};
      fedEffect = {};
      listWindow = {};
    }
    return;
  }
  if (after.chomp > before.chomp) chomp();
  if (forcedDam < 0) logChange(after.dam - before.dam);
  if (!forcedFed.of) {
    if ((before.fed.of && !after.fed.of) || after.fed.lit < before.fed.lit) {
      fedEffect = {};  // the meter reset while the face was covered
    } else if (after.fed.of && before.fedBurst && after.fedBurst && *after.fedBurst > *before.fedBurst) {
      queueFedBurst(before.fed.lit);
    }
  }
}

// The yum goes with the picture: a celebration that waits behind a card or the list plays its sound when it shows,
// never while something else is on screen (Sahar, Dec 16).
void ui::pollFedSound(const Board& board) {
  if (!fedEffect.soundPending) return;
  if (board.muted || !(board.talkMode || board.chimeMode) ||
      board.beaver.mood == Mood::Asleep || forcedMood == Mood::Asleep) {
    fedEffect.soundPending = false;
    return;
  }
  const bool visible = shownLayout == Layout::Face && !fedEffect.pending && fedEffect.start;
  if (!visible) return;
  const uint32_t frame = fedEffect.frame;
  if (frame < kPatPeak) return;
  // A slow frame can skip the first tick of the flash. Never retry over speech (Dec 15).
  fedEffect.soundPending = false;
  if ((frame - kPatPeak) * kFrameMs < kFedFlashMs) {
    Serial.println(audio::playYum() ? "[bb] yum" : "[bb] yum skipped: the speaker is busy");
  }
}

bool ui::fedCelebrating(uint32_t now) {
  return shownLayout == Layout::Face && fedEffect.start && now - *fedEffect.start < kPatMs;
}

#ifdef BEAVER_DEV_CONSOLE
bool ui::previewPending() { return previewChanged; }

void ui::forceMood(Mood mood) {
  forcedMood = mood;
  previewChanged = true;
  listWindow = {};
  if (mood == Mood::Idle) {
    forcedDam = -1;
    forcedFed = {};
    fedEffect = {};
    forcedLunch = String();
    forcedBagEta = "";
    biteEffect = {};
    deltaEffect = {};
  }
}

void ui::forceDam(int32_t logs) {
  previewChanged = true;
  deltaEffect = {};
  if (forcedDam >= 0) logChange(logs - forcedDam);
  forcedDam = logs;
}

void ui::forceFed(int lit) {
  forcedFed = lit < 0 ? Fed{} : Fed{static_cast<uint8_t>(lit), 8, "2.5M"};
  fedEffect = {};
  listWindow = {};
  previewChanged = true;
}

void ui::fedBurst() {
  queueFedBurst();
  listWindow = {};
  previewChanged = true;
}

void ui::forceLunch(const String& label) {
  forcedLunch = label;
  previewChanged = true;
}

void ui::forceBag(const String& eta) {
  forcedBagEta = eta;
  previewChanged = true;
}

void ui::forceSuggestion(const String& text) {
  forcedSuggestion = text;
  previewChanged = true;
}
#endif

bool ui::validSuggestion(const char* text, size_t length) {
  return length && length <= 60 && std::all_of(text, text + length, [](char c) { return c >= ' ' && c <= '~'; });
}

bool ui::previewingSuggestion() { return !forcedSuggestion.isEmpty(); }

const String& ui::rowSuggestion(const BoardRow& row, int index) {
  return index == 0 && previewingSuggestion() ? forcedSuggestion : row.suggestion;
}

void ui::chomp() {
  biteEffect.pending = true;
  previewChanged = true;
}

bool ui::hasBeaver(const Beaver& beaver) {
  return beaver.mood != Mood::Idle || forcedMood != Mood::Idle || forcedDam >= 0 ||
         forcedFed.of || fedEffect.pending || running(fedEffect.start, millis(), kPatMs) ||
         !forcedLunch.isEmpty() || !forcedBagEta.isEmpty() || biteEffect.pending || running(biteEffect.start, millis(), 1000);
}

bool ui::beaverFrameDue(uint32_t now, uint32_t lastFrame, bool normalDue) {
  if (previewChanged) return true;
  if (usageDue && static_cast<int32_t>(now - *usageDue) >= 0 && !dimmed) return true;
  if (shownLayout == Layout::Other || shownLayout == Layout::Board) return normalDue;
  // A burst can start halfway through a blink tick. Pace it from its own first frame (Dec 15).
  if (shownLayout == Layout::Face && fedEffect.start)
    return (now - *fedEffect.start) / kFrameMs != fedEffect.tick;
  if (dimmed && now - lastFrame < 1000) return false;
  if (restUntil && !tapMarkShown(now)) return static_cast<int32_t>(now - *restUntil) >= 0;
  // A 150 ms slide frame can skip the entire one-frame blink (Dec 15).
  return now / kFrameMs != lastFrame / kFrameMs;
}

ui::FaceTarget ui::faceTarget(int x, int y) {
  if (shownLayout != Layout::Face) return FaceTarget::None;
  if (shownLunch && Box{0, kLunch.y, kWidth, 44}.contains(x, y)) return FaceTarget::Lunch;
  if (shownBag.contains(x, y) || shownBagCaption.contains(x, y)) return FaceTarget::Bag;
  return FaceTarget::List;
}

// A decision card or speech can cover the board. Start the 30 seconds on the first list frame.
void ui::showList() { listWindow.pending = true; }
void ui::showFace() { listWindow = {}; }  // Home in the control center: the beaver's own screen, not the list

void ui::listActivity(uint32_t now) {
  // Touches in a row panel or New task also extend the list underneath it.
  if (!listWindow.pending && (shownLayout == Layout::List || running(listWindow.start, now, kListMs)))
    listWindow.start = now;
}

namespace {
// Every frame goes to the screen through here: in demo mode a scripted tap leaves a ring on it for a moment, white
// with a blue edge, shrinking as it fades (the post's video: viewers see where the "finger" touched).
String feedbackText;
bool liveMark = false;
void pushFrame(Layout layout = Layout::Other) {
  shownLayout = layout;
  if (layout != Layout::Board && layout != Layout::List) usageStarted = usageDue = std::nullopt;
  if (layout != Layout::Face && layout != Layout::List) restUntil.reset();
  previewChanged = false;
#ifdef BEAVER_DEV_CONSOLE
  const uint32_t now = millis();
  if (ui::demo && ui::tapMarkShown(now)) {
    const int r = 24 - static_cast<int>(8 * (now - tapMarkAt) / kTapMarkMs);
    for (int k = 0; k < 3; ++k) canvas.drawCircle(tapMarkX, tapMarkY, r - k, 0xFFFFFF);
    canvas.drawCircle(tapMarkX, tapMarkY, r + 1, 0x1F49C7);
    canvas.drawCircle(tapMarkX, tapMarkY, r + 2, 0x1F49C7);
  }
#endif
  if (liveMark) canvas.fillCircle(6, 22, 3, ds::kWater);
  if (!feedbackText.isEmpty()) {
    const int w = std::min(296, ds::width(ds::Type::Caption, feedbackText) + 16);
    canvas.fillRoundRect(308 - w, 2, w, 20, 10, ds::kGroup);
    ds::line(ds::Type::Caption, ds::kRed, feedbackText, 300, 12, w - 16, baseline_right, ds::kGroup);
  }
  canvas.pushSprite(0, 0);
}
bool canvasReady = false;
bool night = false;  // the idle carousel's Night view keeps the backlight dim until it wakes
uint32_t lastActivity = 0;
uint32_t lastPowerCheck = 0;

enum class Eyes { Open, Closed, Happy, Focused, Crossed, Up, Drooping, Wide, Curious };

struct Pose {
  uint32_t sky;
  Eyes eyes;
  int bob = 0, tail = 33, puff = 0, full = 0;
  bool open = false;
  int grip = 0;
  struct Hands { int lx, ly, rx, ry; } hands{};
  int pat = -1;
};

// Belly pat B, in 125 ms ticks. Only the head and body bob, so the feet stay on the deck (Dec 15).
Pose bellyPat(int f) {
  Pose p{0xBDE6DF, Eyes::Happy};
  if (f < 5) {
    constexpr int widths[] = {26, 24, 20, 16, 12};
    p.grip = widths[f];
    p.puff = f == 0;
    p.open = f == 1 || f == 3;
    p.bob = -int(p.open);
    p.tail = 32 - 2 * ((f + 2) / 2 % 2);
    if (f == 3) p.eyes = Eyes::Closed;
    return p;
  }
  if (f == 5) {
    p.hands = {25, 22, 33, 22};
    p.puff = 1;
    p.eyes = Eyes::Closed;
    p.bob = 1;
  } else if (f == 6) {
    p.hands = {20, 26, 38, 26};
    p.puff = 2;
    p.full = 1;
    p.bob = -1;
  } else {
    const int t = f - kPatPeak;
    p.puff = t < 9 ? 3 : t < 12 ? 2 : t < 14 ? 1 : 0;
    p.full = t < 13 ? 2 : 1;
    if (t < 12) {
      constexpr int left[] = {27, 27, 24, 21}, right[] = {31, 31, 34, 37};
      constexpr int y[] = {32, 32, 29, 27}, bob[] = {1, 0, -1, -1};
      const int pat = t % 4;
      const bool side = t / 4 % 2;
      p.hands = {side ? 24 : left[pat], side ? 31 : y[pat], side ? right[pat] : 34, side ? y[pat] : 31};
      p.bob = bob[pat];
      p.tail = 30 + pat;
      if (!pat && t) p.eyes = Eyes::Closed;
      if (pat < 2) p.pat = side ? p.hands.rx + 4 : p.hands.lx + 1;
      return p;
    }
    p.hands = t < 14 ? Pose::Hands{24, 30, 34, 30} : Pose::Hands{26, 31, 32, 31};
    if (t == 13) p.eyes = Eyes::Closed;
    p.bob = t == 13;
    p.open = t == 14 || t == 15;
  }
  p.tail = 33 + p.bob;
  return p;
}

Pose poseFor(Mood mood, uint32_t frame = 0) {
  switch (mood) {
    case Mood::BellyPat:  return bellyPat(frame);
    case Mood::Asleep:    return {0x1C2A4A, Eyes::Closed};
    case Mood::Listening: return {0xBFE3DC, Eyes::Open};
    case Mood::Thinking:  return {0xBFE3DC, Eyes::Focused};
    case Mood::Confirm:   return {0xFFD98A, Eyes::Open};
    case Mood::Ordered:   return {0xFFE680, Eyes::Happy};
    case Mood::Tracking:  return {0x9FB4C4, Eyes::Open};
    case Mood::Error:     return {0xE3B1A6, Eyes::Crossed};
    case Mood::NoBackend: return {0x66737E, Eyes::Closed};
    case Mood::Resting:   return {0xBDE6DF, Eyes::Open};
    case Mood::Busy:
    case Mood::Chomp:     return {0xBDE6DF, Eyes::Happy};
    case Mood::Perked:    return {0xA6E8E0, Eyes::Curious};
    case Mood::Hungry:    return {0xC3CED2, Eyes::Drooping};
    case Mood::Panic:     return {0xFF963F, Eyes::Wide};
    case Mood::Fainted:   return {0x939BA9, Eyes::Crossed};
    case Mood::Idle:
    case Mood::Speaking:
      break;
  }
  return {0xC5DECF, Eyes::Open};
}

// Art pixel edges in screen pixels: the 64x48 artwork scales to its box at any size (at 96x72, cells are 1 or 2 px).
// The box is kBeaver except while an idle view draws the beaver elsewhere (ui::kit::beaver).
ui::Box art = ui::kBeaver;
int artX(int x) { return art.x + x * art.width / 64; }
int artY(int y) { return art.y + y * art.height / 48; }

void pixel(int x, int y, int w, int h, uint32_t color) {
  const int left = artX(x), top = artY(y);
  canvas.fillRect(left, top, artX(x + w) - left, artY(y + h) - top, color);
}

void roundPixel(int x, int y, int w, int h, uint32_t color) {
  pixel(x + 2, y, w - 4, h, color);
  pixel(x + 1, y + 1, w - 2, h - 2, color);
  pixel(x, y + 2, w, h - 4, color);
}

void eye(Eyes eyes, int x, int y) {
  switch (eyes) {
    case Eyes::Closed:
      pixel(x - 1, y + 1, 4, 1, kNose);
      break;
    case Eyes::Happy:
      pixel(x - 1, y + 1, 1, 1, kNose);
      pixel(x, y, 2, 1, kNose);
      pixel(x + 2, y + 1, 1, 1, kNose);
      break;
    case Eyes::Crossed:
      pixel(x - 1, y, 1, 1, kNose);
      pixel(x + 2, y, 1, 1, kNose);
      pixel(x, y + 1, 2, 1, kNose);
      pixel(x - 1, y + 2, 1, 1, kNose);
      pixel(x + 2, y + 2, 1, 1, kNose);
      break;
    case Eyes::Focused:
      pixel(x, y + 1, 2, 2, kNose);
      pixel(x - 1, y - 1, 4, 1, kDarkFur);
      break;
    case Eyes::Up:
    case Eyes::Wide: {
      const bool up = eyes == Eyes::Up;
      pixel(x - 2, y - 1, 6, 4, kWhite);
      pixel(x - 1, y - 2, 4, 6, kWhite);
      pixel(x, y, 2, 2, kNose);
      if (up) {
        pixel(x - 1, y - 1, 4, 2, kNose);
        pixel(x - 1, y - 1, 1, 1, kWhite);
      }
      break;
    }
    case Eyes::Drooping:
      pixel(x - 2, y + 1, 6, 1, kNose);
      pixel(x - 1, y + 2, 4, 2, kWhite);
      pixel(x, y + 2, 2, 2, kNose);
      break;
    case Eyes::Open:
      pixel(x, y, 2, 3, kNose);
      pixel(x, y, 1, 1, kWhite);
      break;
    case Eyes::Curious:  // needs you (Dec 15): its own dark eyes with raised brows. The wide white eyes looked scary.
      pixel(x, y, 2, 3, kNose);
      pixel(x, y, 1, 1, kWhite);
      pixel(x - 1, y - 2, 1, 1, kDarkFur);
      pixel(x, y - 3, 2, 1, kDarkFur);
      pixel(x + 2, y - 2, 1, 1, kDarkFur);
      break;
  }
}

void face(int x, int y, Eyes eyes, bool mouthOpen, int puff = 0) {
  const bool droop = eyes == Eyes::Drooping;
  const int ear = eyes == Eyes::Up || eyes == Eyes::Curious ? y - 4 : droop ? y + 3 : y - 2;
  const int out = droop ? 3 : 0;
  roundPixel(x - out, ear, 6, 6, kDarkFur);
  roundPixel(x + 18 + out, ear, 6, 6, kDarkFur);
  pixel(x + 2 - out, ear + 1, 2, 2, 0xC99072);
  pixel(x + 20 + out, ear + 1, 2, 2, 0xC99072);
  roundPixel(x + 1, y, 22, 17, kFur);
  if (puff) {
    roundPixel(x + 1 - puff, y + 8, 22 + 2 * puff, 9, kFur);
    for (int dx : {4 - puff, 12}) {
      roundPixel(x + dx, y + 9, 8 + puff, 8, kBelly);
      pixel(x + dx + (dx == 12 ? 4 : 1), y + 10, 3, 1, 0xC99072);
    }
  }
  roundPixel(x + 6, y + 9, 12, 8, kBelly);
  pixel(x + 10, y + 9, 4, 2, kNose);
  if (mouthOpen) pixel(x + 9, y + 12, 6, 4, kNose);
  else pixel(x + 9, y + 11, 6, 1, kDarkFur);
  pixel(x + 10, y + 12, 2, mouthOpen ? 2 : 3, kTooth);
  pixel(x + 12, y + 12, 2, mouthOpen ? 2 : 3, kDarkTooth);
  eye(eyes, x + 6, y + 5);
  eye(eyes, x + 16, y + 5);
}

// A round cut end and a strip of bark in the light, both on the stick and on the dam (Dec 15).
void logPixel(int x, int y, int width) {
  roundPixel(x, y, width, 5, kDarkLog);
  pixel(x + 1, y + 1, width - 2, 3, kLog);
  pixel(x + 2, y + 1, width - 5, 1, kLightLog);
  pixel(x + 3, y + 3, 3, 1, kDarkLog);
  pixel(x + width - 5, y, 3, 5, kDarkLog);
  pixel(x + width - 4, y + 1, 3, 3, kBelly);
  pixel(x + width - 3, y + 2, 1, 1, kDarkLog);
}

void chips(uint32_t frame, bool fast) {
  // Stagger the chips so one is in the air even with the jaw shut.
  constexpr int lift[] = {0, 4, 6, 6, 4, 1};
  for (int i = 0; i < (fast ? 6 : 2); ++i) {
    const int t = (frame + i) % 6;
    const int x = i % 2 ? 45 + 3 * t : 17 - 3 * t;
    const int top = 22 - lift[t] * (fast ? 2 : 1) - i / 2;
    pixel(x, top, 2 - t % 2, 1 + t % 2, kDarkLog);
    pixel(x + t % 2, top - 1, 2, 1, kTooth);
  }
}

void gnaw(uint32_t frame, bool fast, int width = 30, int y = 24) {
  const int left = 32 - width / 2, inset = (width - 8) / 4;
  logPixel(left, y, width);
  pixel(30, y, 4, 1, kBelly);
  pixel(31, y + 1, 2, 1, kBelly);
  for (int x : {left + inset, left + width - 5 - inset}) {
    roundPixel(x, y + 1, 5, 7, kDarkFur);
    pixel(x + 1, y + 2, 3, 2, kFur);
  }
  chips(frame, fast);
}

// Twisted paper handles, a folded lip and a heart stamped on the front. Return the painted box for taps.
ui::Box takeoutBag(int x, int y) {
  constexpr uint32_t paper = 0xDB9852, fold = 0xF6C986, shade = 0xA25C30, ink = 0xA43929;
  for (int i : {0, 2}) {
    const uint32_t handle = i ? fold : kDarkLog;
    pixel(x + 5 + i, y, 6, 1, handle);
    pixel(x + 4 + i, y + 1, 1, 3, handle);
    pixel(x + 11 + i, y + 1, 1, 3, handle);
  }
  pixel(x, y + 4, 18, 12, kDarkLog);
  pixel(x + 1, y + 5, 16, 10, paper);
  pixel(x + 14, y + 5, 3, 10, shade);
  pixel(x + 1, y + 5, 16, 2, fold);
  pixel(x + 1, y + 7, 16, 1, shade);
  pixel(x + 5, y + 9, 2, 1, ink);
  pixel(x + 8, y + 9, 2, 1, ink);
  pixel(x + 5, y + 10, 5, 1, ink);
  pixel(x + 6, y + 11, 3, 1, ink);
  pixel(x + 7, y + 12, 1, 1, ink);
  return {artX(x), artY(y), artX(x + 18) - artX(x), artY(y + 16) - artY(y)};
}

void paw(int x, int y) {
  roundPixel(x, y, 6, 6, kDarkFur);
  pixel(x + 1, y + 1, 4, 2, kFur);
}

void arm(int ax, int ay, int bx, int by) {
  const int dx = bx - ax, dy = by - ay;
  const int n = std::max({1, abs(dx), abs(dy)});
  // Round half steps toward +infinity like the preview, even on the way up (Dec 15).
  for (bool fill : {false, true}) {
    for (int i = 0; i <= n; ++i) {
      const int x = (ax * n + i * dx + n / 2) / n;
      const int y = (ay * n + i * dy + n / 2) / n;
      if (fill) pixel(x - 1, y - 2, 2, 3, kFur);
      else pixel(x - 2, y - 2, 4, 4, kDarkFur);
    }
  }
}

// Only the middle of the transparent 64x48 box is clear between the request and the progress line.
void fetching(int cx, int cy, uint32_t now) {
  art = {cx - 32, cy - 24, 64, 48};
  const int step = now / 250 % 4;  // the working screen repaints every 250 ms
  const int bob = step % 2;
  for (int i : {0, 1}) pixel(14 - (step + 2 * i) % 4 * 3, 22 + i * 4, 5, 1, ds::kLabel3);
  roundPixel(8, 30 + 2 * bob, 16, 7, kDarkFur);
  for (int x : {11, 15, 19}) pixel(x, 32 + 2 * bob, 2, 2, kFur);
  // Reach, plant, push off and tuck. The far foot is half a cycle ahead.
  constexpr int footX[] = {36, 26, 17, 30}, footY[] = {38, 39, 36, 37};
  for (int leg : {(step + 2) % 4, step}) {
    pixel(footX[leg], footY[leg], 7, 4, kDarkFur);
    pixel(footX[leg] + 1, footY[leg] + 2, 5, 2, leg == step ? kLightLog : kFur);
  }
  roundPixel(21, 24 + bob, 19, 15, kFur);
  roundPixel(26, 28 + bob, 12, 10, kBelly);
  face(20, 11 + bob, Eyes::Open, false);
  takeoutBag(36 + bob, 23 + bob);
  paw(33 + bob, 29 + bob);
  art = ui::kBeaver;
}

void onBack() {
  roundPixel(45, 34, 15, 6, kDarkFur);
  for (int x : {49, 53, 57}) pixel(x, 36, 1, 2, kFur);
  for (int x : {40, 48}) {  // two soles in the air
    pixel(x, 23, 4, 9, kFur);
    roundPixel(x - 1, 20, 6, 6, kDarkFur);
    pixel(x + 1, 21, 2, 2, 0xC99072);
  }
  roundPixel(23, 27, 30, 14, kFur);
  roundPixel(27, 27, 19, 9, kBelly);
  roundPixel(31, 24, 5, 7, kDarkFur);
  roundPixel(33, 32, 6, 5, kDarkFur);
  face(7, 24, Eyes::Crossed, true);
  pixel(20, 38, 2, 3, 0xFF8984);
}

void sleepLetters(uint32_t frame) {
  for (int i = 0; i < 3; ++i) {
    const int rise = (frame / 2 + i * 6) % 18;
    const int x = 44 + rise / 9, y = 20 - rise;
    pixel(x, y, 4, 1, kWhite);
    pixel(x + 2, y + 1, 1, 1, kWhite);
    pixel(x + 1, y + 2, 1, 1, kWhite);
    pixel(x, y + 3, 4, 1, kWhite);
  }
}

// Continue the scene to the edges of the panel. The pond leaves the silhouette clear even at night (Dec 15).
void pond(bool night) {
  const uint32_t far = night ? 0x34466D : 0x95CABA;
  const uint32_t near = night ? 0x263857 : 0x64AD98;
  if (!night) {
    for (int x : {-7, 48}) {
      const int y = x < 0 ? 10 : 6;
      pixel(x, y, 15, 2, 0xEFFFF0);
      pixel(x + 3, y - 2, 9, 2, 0xEFFFF0);
      pixel(x + 5, y - 3, 4, 1, 0xEFFFF0);
    }
  }
  for (int x : {-18, -7, 4, 13, 49, 58, 67, 79}) {
    const int y = 16 + (x + 18) % 8;
    for (int j = 0; j < 5; ++j) pixel(x - j, y + 2 * j, 1 + j * 2, 33 - y - 2 * j, far);
  }
  pixel(-22, 31, 108, 3, near);
  pixel(-22, 34, 108, 7, night ? 0x354F78 : 0x76C5CA);
  for (int x = -20; x < 84; x += 16) {
    pixel(x, 35, 6, 1, far);
    pixel(x + 8, 38, 4, 1, night ? 0x6786AC : 0xBAEAE1);
  }
}

ui::Box fedBox() { return {8, 6, 108, shownLunch ? 22 : 26}; }

ui::Box fedLabelBox() {
  const auto pill = fedBox();
  return {pill.x, pill.y + pill.height + 4, pill.width, 20};
}

uint32_t burstAge(int frame) {
  return frame < kPatPeak ? kFedMs : fedEffect.age - kPatPeak * kFrameMs;
}

// Small staggered arcs behind the beaver. Calculate from elapsed time so a slow frame can't stall a piece.
void fedConfetti(uint32_t elapsed) {
  if (elapsed >= kFedMs) return;
  constexpr uint32_t colors[] = {kTooth, 0xFF453A, 0x0A84FF, 0x30D158, 0xFFDA32};
  const auto pill = fedBox(), label = fedLabelBox();
  for (int i = 0; i < 30; ++i) {
    const int t = int(elapsed) - i % 4 * 50;
    if (t < 0) continue;
    // The first pieces clear the two labels at their edges, the rest rise and fall back past them.
    const int vx = i * 37 % 101 - 50, vy = i * 23 % 100 - 82;
    const int x = pill.x - 6 + i * 47 % (pill.width + 12) + vx * t / 1000;
    const int y0 = i % 3 == 0 ? label.y + label.height - 2
                 : i % 3 == 1 ? pill.y + pill.height : pill.y - 3;
    const int y = y0 + vy * t / 1000 + (62 + i * 17 % 38) * t * t / 1000000;
    const bool sideways = (t / 175 + i) % 2;
    canvas.fillRect(x, y, sideways ? 5 : 3, sideways ? 3 : 5, colors[i % 5]);
  }
}

void beaver(Mood mood, bool speaking, uint32_t frame, bool sky = true, bool boardScene = false, ui::Box* bag = nullptr) {
  const bool sleeping = mood == Mood::Asleep;
  const bool working = mood == Mood::Thinking;
  const bool wide = boardScene && art.width > 64;
  const bool patting = mood == Mood::BellyPat;
  const bool chewing = mood == Mood::Busy || mood == Mood::Chomp;
  const bool fast = mood == Mood::Chomp;
  const int bite = chewing ? (fast ? frame : frame * 2 / 3) % 2 : 0;
  const Pose pose = poseFor(mood, frame);
  canvas.setClipRect(wide ? 0 : art.x, art.y, wide ? kWidth : art.width, art.height);
  if (sky) {
    const int left = wide ? -22 : 0, width = wide ? 108 : 64;
    pixel(left, 0, width, 48, pose.sky);
    if (wide) {
      pond(sleeping);
      if (patting) fedConfetti(burstAge(frame));
    }
    if (sleeping) {
      constexpr int stars[][2] = {{6, 5}, {15, 12}, {38, 4}, {58, 17}, {10, 24}, {30, 9}};
      for (const auto& star : stars) {
        if ((frame + star[0]) % 7) pixel(star[0], star[1], 1, 1, kWhite);
      }
      roundPixel(50, 4, 8, 8, 0xF4EBC8);
    }
    if (working) roundPixel(6, 14, 8, 8, 0xFFD45E);

    pixel(left, 41, width, 7, kLog);
    pixel(left, 41, width, 1, kLightLog);
    pixel(left, 43, width, 1, kDarkLog);
    pixel(left, 46, width, 1, kDarkLog);
    for (int i = wide ? -2 : 0; i < (wide ? 8 : 6); ++i) {
      pixel(4 + i * 11, 41, 1, 2, kDarkLog);
      pixel(9 + i * 11, 44, 1, 2, kDarkLog);
    }
  }

  if (mood == Mood::Fainted) {
    onBack();
    if (bag) *bag = takeoutBag(art.width == kFullArt.width ? -12 : -15, 25);  // on the planks left of the head
    canvas.clearClipRect();
    return;
  }
  if (sleeping && boardScene) sleepLetters(frame);
  const int shake = mood == Mood::Panic && frame % 2 ? artX(1) - artX(0) : 0;
  art.x += shake;
  int bob = sleeping ? (frame >> 3) % 2 : 0;
  if (mood == Mood::Perked) bob = -2;
  if (mood == Mood::Hungry) bob = 2 + (frame / 12) % 2;
  if (chewing) bob = -bite;
  if (patting) bob = pose.bob;
  const int head = 9 + bob;
  const int tail = patting ? pose.tail : chewing ? 32 - 2 * ((frame / 2) % 2)
                                                : 33 + bob + (working ? (frame >> 2) % 2 : 0);
  roundPixel(40, tail, 11, 7, kDarkFur);
  for (int i = 0; i < 3; ++i) {
    pixel(43 + i * 3, tail + 2, 1, 1, kFur);
    pixel(42 + i * 3, tail + 4, 1, 1, kFur);
  }
  pixel(25, 40, 4, 1, kDarkFur);
  pixel(35, 40, 4, 1, kDarkFur);
  roundPixel(23 - pose.full, 26 + bob, 18 + 2 * pose.full, 14 - bob, kFur);
  roundPixel(27 - pose.full, 29 + bob, 10 + 2 * pose.full, 10 - bob, kBelly);
  const auto& hands = pose.hands;
  if (patting && !pose.grip) {
    arm(24, 28 + bob, hands.lx + 3, hands.ly + 3);
    arm(40, 28 + bob, hands.rx + 3, hands.ry + 3);
  }
  const bool blink = mood == Mood::Resting && frame % kBlinkFrames == kBlinkFrames - 1;
  face(20, head, blink ? Eyes::Closed : pose.eyes,
       pose.open || (speaking && frame % 2) || mood == Mood::Ordered || mood == Mood::Panic || bite, pose.puff);

  if (pose.grip) {
    gnaw(frame + 2, true, pose.grip, frame < 2 ? 24 : 23);
  } else if (patting) {
    paw(hands.lx, hands.ly);
    paw(hands.rx, hands.ry);
    if (frame == 5) chips(frame, false);
    if (pose.pat >= 0) {
      const int d = (frame - kPatPeak) % 4;
      pixel(pose.pat - 3 - d, 37, 2, 1, kWhite);
      pixel(pose.pat + 3 + d, 37, 2, 1, kWhite);
      pixel(pose.pat, 38 + d, 1, 2, kWhite);
    }
  } else if (bag && !sleeping) {
    *bag = takeoutBag(23, 24);
    paw(20, 30);
    paw(38, 30);
  } else if (chewing) {
    gnaw(frame, fast);
  } else if (working) {
    roundPixel(24, 32, 16, 8, 0xD5DEE0);
    pixel(31, 35, 2, 2, kWhite);
    pixel(21, 32 + frame % 2, 4, 3, kDarkFur);
    pixel(39, 32 + (frame + 1) % 2, 4, 3, kDarkFur);
  } else if (mood == Mood::Perked) {
    // Needs you (Dec 15): one paw waves hello, back and forth, instead of standing stiff with wide eyes.
    pixel(21, 29 + bob, 3, 5, kDarkFur);
    const int wx = 44 + (frame / 2) % 2;
    arm(41, 28 + bob, wx + 2, 21 + bob);
    paw(wx, 17 + bob);
  } else {
    pixel(21, 29 + bob, 3, 5, kDarkFur);
    pixel(40, 29 + bob, 3, 5, kDarkFur);
    if (bag) *bag = takeoutBag(1, 25);  // asleep, set it down on the planks
  }

  if (mood == Mood::Perked) {
    pixel(52, 3, 3, 6, kNose);
    pixel(53, 4, 1, 4, kTooth);
    pixel(52, 10, 3, 2, kNose);
  } else if (mood == Mood::Panic) {
    const int y = 9 + frame % 4;
    pixel(46, y, 1, 3, 0x1877C1);
    pixel(45, y + 2, 3, 5, 0x1877C1);
    pixel(44, y + 3, 5, 3, 0x1877C1);
    pixel(45, y + 3, 2, 2, 0x68DCFF);
    pixel(45, y + 3, 1, 1, kWhite);
  }
  art.x -= shake;
  canvas.clearClipRect();
}

// Font2 only has ASCII glyphs: fold typographic punctuation and Latin-1 letters to ASCII, "?" otherwise.
String plain(const String& in) {
  static const char kLatin1[] = "AAAAAAACEEEEIIIIDNOOOOOxOUUUUYTsaaaaaaaceeeeiiiidnooooo/ouuuuyty";
  String out;
  out.reserve(in.length());
  const size_t length = in.length();
  for (size_t i = 0; i < length;) {
    const uint8_t c = in[i];
    if (c < 0x80) {
      out += static_cast<char>(c);
      ++i;
      continue;
    }
    int extra = (c & 0xE0) == 0xC0 ? 1 : (c & 0xF0) == 0xE0 ? 2 : (c & 0xF8) == 0xF0 ? 3 : 0;
    uint32_t cp = extra == 1 ? c & 0x1F : extra == 2 ? c & 0x0F : c & 0x07;
    if (extra == 0 || i + extra >= length) {
      ++i;
      continue;
    }
    for (int k = 1; k <= extra; ++k) cp = (cp << 6) | (static_cast<uint8_t>(in[i + k]) & 0x3F);
    i += extra + 1;
    if (cp == 0x2018 || cp == 0x2019 || cp == 0x201B || cp == 0x2032) out += '\'';
    else if (cp == 0x201C || cp == 0x201D || cp == 0x2033) out += '"';
    else if (cp == 0x2013 || cp == 0x2014 || cp == 0x2212) out += '-';
    else if (cp == 0x2026) out += "...";
    else if (cp == 0x00B7 || cp == 0x00A0 || cp == 0x2009 || cp == 0x202F) out += ' ';
    else if (cp == 0x00D7) out += 'x';
    else if (cp >= 0xC0 && cp <= 0xFF) out += kLatin1[cp - 0xC0];
    else out += '?';
  }
  return out;
}

void fittedLine(const String& text, int x, int y, int width) {
  if (text.isEmpty()) return;
  if (canvas.textWidth(text) <= width) {
    canvas.drawString(text, x, y);
    return;
  }

  const int limit = width - canvas.textWidth("...");
  String line = text;
  do {
    size_t end = line.length() - 1;
    // Remove a whole character so a clipped name still contains valid UTF-8.
    while (end > 0 && (uint8_t(line[end]) & 0xC0) == 0x80) --end;
    line.remove(end);
  } while (!line.isEmpty() && canvas.textWidth(line) > limit);
  canvas.drawString(line + "...", x, y);
}

using ds::Type;
using ds::Control;

// A board row's agent ("Claude Code", "Codex", "Devin") as the logo the usage line draws; "" for anything else.
const char* agentLogo(const String& agent) {
  return agent.startsWith("Claude") ? "claude" : agent.startsWith("Codex") ? "codex"
       : agent.startsWith("Devin") ? "devin" : agent.startsWith("Antigravity") ? "antigravity" : "";
}

const char* moodWord(Mood mood) {
  switch (mood) {
    case Mood::Thinking: return "Thinking";
    case Mood::Error:    return "Error";
    case Mood::Tracking: return "On its way";
    case Mood::Asleep:   return "Asleep";
    case Mood::Speaking: return "Speaking";
    case Mood::Listening: return "Listening";
    default:             return "Ready";
  }
}

String elapsed(uint32_t seconds) {
  if (seconds < 60) return String(seconds) + "s";
  if (seconds < 3600) return String(seconds / 60) + "m";
  return String(seconds / 3600) + "h " + String((seconds % 3600) / 60) + "m";
}

// A row's time (Dec 4): how long it has been running while it works; otherwise how long ago it last did
// something ("12m ago", "3h ago"), so an old chat reads as old instead of as a long task.
String rowTime(const ui::BoardRow& row, uint32_t seconds) {
  if (row.state == ui::RowState::Working) return elapsed(seconds);
  if (seconds < 60) return "now";
  if (seconds < 3600) return String(seconds / 60) + "m ago";
  if (seconds < 86400) return String(seconds / 3600) + "h ago";
  return String(seconds / 86400) + "d ago";
}

// The prompt cache's last ten minutes on an idle Claude Code row (backend/cache_watch.py): "cache 9m", in orange,
// counted down on the device from what the board said. Otherwise the row's usual time.
uint32_t cacheWarnSeconds = 600;  // the lab's cache_warn: ten minutes, or half of a shorter cache

bool cacheEnding(const ui::BoardRow& row, uint32_t extra) {
  return row.state != ui::RowState::Working && row.cache > extra && row.cache - extra <= cacheWarnSeconds;
}

String rowClock(const ui::BoardRow& row, uint32_t extra) {
  if (cacheEnding(row, extra)) return "cache " + String((row.cache - extra + 59) / 60) + "m";
  return rowTime(row, row.age + extra);
}

// Dec 16: the board and the list share the same hit map. Only the fifth chat changes the fourth band.
int32_t clockSeconds = -1;
uint8_t dotsCount = 0, dotsCurrent = 0;
constexpr ui::Box kTaskHit{212, 0, 108, 44};
bool shownListTask = false, namesMoving = false;
int pressedRow = -1;
bool taskDown = false;
int listShown = 0;

ui::Box mainRowBox(int i) {
  if (i < 0 || i >= listShown) return {};
  if (listShown == 5 && i >= 3) return {i == 3 ? 8 : 164, 176, 148, 44};
  const int height = listShown > 3 ? 44 : 52;
  return {8, 44 + i * height, 304, height};
}

String clockLabel(int32_t seconds) {
  if (seconds < 0) return {};
  char clock[8];
  const int hour = seconds / 3600 % 12;
  snprintf(clock, sizeof clock, "%d:%02d", hour ? hour : 12, int(seconds / 60 % 60));
  return clock;
}

void boardClock(int x, int y, uint32_t color, uint32_t bg = ds::kBg) {
  if (clockSeconds >= 0) {
    const int hours = clockSeconds / 3600, minutes = clockSeconds / 60 % 60;
    char clock[8];
    snprintf(clock, sizeof clock, "%d:%02d", hours % 12 == 0 ? 12 : hours % 12, minutes);
    ds::text(ds::Type::Subhead, color, clock, x, y, ds::kW, top_left, bg);
  }
}

// Return the right edge still available for text, including a gap before the icons.
int statusIcons(const ui::Board& board, int y, uint32_t color = ds::kLabel, uint32_t bg = ds::kBg,
                int right = ds::kW - ds::kMargin) {
  if (board.muted || board.chimeMode) {
    ds::icon(board.muted ? ds::Icon::Mute : ds::Icon::Chime, right - 15, y, 15, color, bg);
    right -= 21;
  }
  if (board.focus) {
    ds::icon(ds::Icon::Moon, right - 15, y, 15, color, bg);
    right -= 21;
  }
  if (net::remoteConnected()) {
    const int cx = right - 8, cy = y + 7;
    canvas.drawCircle(cx, cy, 7, color);
    canvas.drawEllipse(cx, cy, 3, 7, color);
    canvas.drawFastHLine(cx - 7, cy, 15, color);
    right -= 21;
  }
  return right;
}

void ambientHeader(const ui::Board& board, Mood mood, uint32_t frame) {
  ui::kit::beaver({12, 4, 24, 18}, mood, false, frame);
  ds::line(Type::Caption, ds::kLabel2, clockLabel(clockSeconds), 44, 13, 72);
  statusIcons(board, 5);
}

int deltaLabel(int cx, int cy) {
  const String label = (damDelta > 0 ? "+" : "") + String(damDelta);
  const int w = ds::width(ds::Type::Headline, label) + 12;
  cx = std::clamp(cx, 32 + w / 2, kWidth - 4 - w / 2);
  canvas.fillRoundRect(cx - w / 2, cy - 10, w, 20, 7, ds::kGroup);
  ds::text(ds::Type::Headline, damDelta > 0 ? ds::kGreen : ds::kOrange, label, cx, cy, ds::kW, middle_center, ds::kGroup);
  return cx - w / 2 + w;
}

// Stand the logs on the same planks as the beaver. At zero only the two posts are left (Dec 15).
void dam(int32_t count, bool changed, Mood mood) {
  const int rows = count >= 20 ? 4 : count >= 10 ? 3 : count >= 5 ? 2 : count ? 1 : 0;
  // At the larger scale there are fewer art pixels beside the tail, especially when lying down.
  const bool expanded = art.width == kFullArt.width;
  const int left = expanded && mood != Mood::Fainted ? 54 : 59;
  const int right = expanded ? 74 : 82;
  for (int x : {left + 1, right - 4}) {
    pixel(x, 37, 3, 4, kDarkLog);
    pixel(x, 37, 3, 1, kBelly);
    pixel(x, 38, 1, 3, kLightLog);
  }
  for (int i = 0; i < rows; ++i) logPixel(left + i + i % 2, 36 - 5 * i, right - left - i * 2);
  if (changed) deltaLabel(artX((left + right) / 2), artY(41 - 5 * std::max(rows, 1)) - 14);
}

void fedPlusOne(int t) {
  const int x = artX(54 + t / 4), y = artY(23 - 2 * t);
  for (int d = 0; d <= 4; ++d) canvas.fillRect(x - 15 + d, y - 6 - d, 31 - 2 * d, 12 + 2 * d, ds::kGroup);

  // B's "+1" is Inter 15/700 fitted to 18 px. Keep just its ink from InterVariable.ttf (Dec 15).
  static constexpr uint8_t alpha[11][16] = {
    {  0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,  73, 208, 223, 218},
    {  0,   0,   0,  16,  32,  16,   0,   0,   0,   0,  12, 164, 255, 255, 255, 249},
    {  0,   0,   0, 128, 255, 128,   0,   0,   0,   0,  48, 255, 190, 147, 255, 249},
    {  0,   0,   0, 128, 255, 128,   0,   0,   0,   0,  37, 100,   1, 112, 255, 249},
    { 32,  57,  57, 156, 255, 156,  57,  57,  32,   0,   0,   0,   0, 112, 255, 249},
    {143, 255, 255, 255, 255, 255, 255, 255, 143,   0,   0,   0,   0, 112, 255, 249},
    { 72, 128, 128, 191, 255, 191, 128, 128,  72,   0,   0,   0,   0, 112, 255, 249},
    {  0,   0,   0, 128, 255, 128,   0,   0,   0,   0,   0,   0,   0, 112, 255, 249},
    {  0,   0,   0, 128, 255, 128,   0,   0,   0,   0,   0,   0,   0, 112, 255, 249},
    {  0,   0,   0,  48,  96,  48,   0,   0,   0,   0,   0,   0,   0, 112, 255, 249},
    {  0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0, 112, 255, 249},
  };
  for (int j = 0; j < 11; ++j) {
    for (int i = 0; i < 16; ++i) {
      if (alpha[j][i]) canvas.fillRectAlpha(x - 8 + i, y - 5 + j, 1, 1, alpha[j][i], ds::kGreen);
    }
  }
}

void boardBeaver(const ui::Box& box, Mood mood, uint32_t frame, int32_t logs = -1, bool changed = false,
                 ui::Box* bag = nullptr) {
  art = box;
  beaver(mood, false, frame, true, true, bag);
  if (logs >= 0) dam(logs, changed, mood);
  if (mood == Mood::BellyPat && frame >= kPatPeak && frame < kPatPeak + 10) fedPlusOne(frame - kPatPeak);
  art = ui::kBeaver;
}

void lunchRow(const String& label) {
  const int cy = kLunch.y + kLunch.height / 2;
  canvas.fillRoundRect(kLunch.x, kLunch.y, kLunch.width, kLunch.height, 12, 0x1C1C1Eu);
  ds::icon(ds::Icon::Bag, ds::kMargin, cy - 11, 22, kBelly, 0x1C1C1Eu);
  const String words = plain(label);
  const int room = 290 - 44;  // up to the chevron: a long name takes the smaller type
  const ds::Type type = ds::width(ds::Type::Title, words) <= room ? ds::Type::Title : ds::Type::Headline;
  ds::text(type, 0xFFFFFFu, words, 44, cy, room, middle_left, 0x1C1C1Eu);
  canvas.drawWideLine(298, cy - 5, 303, cy, 1.3f, 0x98989Fu);
  canvas.drawWideLine(298, cy + 5, 303, cy, 1.3f, 0x98989Fu);
}

void fedPill(const ui::Fed& fed, int frame) {
  const auto b = fedBox();
  const int cy = b.y + b.height / 2;
  const int h = b.height - 12;
  const uint32_t elapsed = burstAge(frame);
  // Several segments can arrive together. Keep the last reading until the first pat (Dec 15).
  int lit = fed.lit;
  if (frame >= 0 && frame < kPatPeak) {
    lit = fedEffect.previousLit >= 0 ? fedEffect.previousLit : std::max(0, lit - 1);
  } else if (frame >= kPatPeak && !lit) {
    lit = 1;  // give fedburst a segment to light on an empty meter (Dec 15)
  }
  canvas.fillRoundRect(b.x, b.y, b.width, b.height, b.height / 2, 0xFFFFFFu);
  ds::text(ds::Type::Subhead, kNose, "Fed", b.x + 8, cy, ds::kW, middle_left, 0xFFFFFFu);

  // Share the same space for other service totals, with two pixels between segments.
  constexpr int track = 64;
  const int count = std::min<int>(fed.of, track / 3);
  for (int i = 0; i < count; ++i) {
    const int x = b.x + 39 + i * track / count;
    const int w = (i + 1) * track / count - i * track / count - 2;
    const bool flash = i + 1 == lit && elapsed < kFedMs && (elapsed / kFedFlashMs) % 2 == 0;
    if (flash) canvas.fillRoundRect(x - 1, cy - h / 2 - 2, w + 2, h + 4, 2, kDarkTooth);
    const uint32_t color = flash ? 0xFFEB83 : i < lit ? kTooth : 0xE2D6C8;
    canvas.fillRoundRect(x, cy - h / 2, w, h, std::min(2, w / 2), color);
  }
  if (elapsed < kFedMs) {
    const auto label = fedLabelBox();
    canvas.fillRoundRect(label.x, label.y, label.width, label.height, label.height / 2, 0x1C1C1Eu);
    ds::text(ds::Type::Subhead, 0xFFFFFFu, "+" + fed.step + " tokens", label.x + label.width / 2,
             label.y + label.height / 2, label.width - 12, middle_center, 0x1C1C1Eu);
  }
}

void bigFace(Mood mood, uint32_t frame, const ui::Board& board, bool changed, uint32_t now) {
  const String& lunch = forcedLunch.isEmpty() ? board.beaver.lunch : forcedLunch;
  shownLunch = !lunch.isEmpty();
  const auto& scene = shownLunch ? kMealArt : kFullArt;
  const int captionTop = scene.y + scene.height;
  const int captionHeight = kLunch.y + (shownLunch ? 0 : kLunch.height) - captionTop;
  const int cy = captionTop + captionHeight / 2;
  const int32_t logs = forcedDam >= 0 ? forcedDam : board.beaver.dam;
  const String& eta = forcedBagEta.isEmpty() ? board.beaver.bagEta : forcedBagEta;
  const bool bag = !eta.isEmpty();
  shownBag = shownBagCaption = {};
  const int pat = fedEffect.showFrame(now);
  const Mood pose = pat >= 0 ? Mood::BellyPat : mood;
  boardBeaver(scene, pose, pat >= 0 ? pat : frame, logs, changed, bag ? &shownBag : nullptr);
  const auto& fed = forcedFed.of ? forcedFed : board.beaver.fed;
  if (fed.of) fedPill(fed, pat);
  else if (pat >= 0) fedPill({6, 8, "2.5M"}, pat);  // standalone console preview on an older service
  statusIcons(board, 7, pose == Mood::Asleep ? kWhite : kNose, poseFor(pose).sky);
  canvas.fillRoundRect(142, 4, 36, 5, 2, pose == Mood::Asleep ? 0x54638C : 0x79B6AB);

  String line = plain(board.beaver.line);
  if ((forcedMood != Mood::Idle && forcedMood != board.beaver.mood) || board.beaver.mood == Mood::Idle) {
    line = mood == Mood::Asleep ? "Quiet hours" : mood == Mood::Busy ? "2 working"
         : mood == Mood::Perked || mood == Mood::Hungry || mood == Mood::Panic || mood == Mood::Fainted
             ? "2 need you" : "All quiet";
  }
  boardClock(12, cy - 8, 0x98989Fu, 0x000000);
  constexpr int kMaxBagLabel = 152;  // leave room for the clock and mood even with a long USB preview
  // Dec 15 (Sahar): "26 logs" read strangely. The pile beside the beaver shows the dam, so only Lunch has a label.
  const String label = bag ? "Lunch " + plain(eta) : String();
  const int width = ds::width(ds::Type::Headline, label);
  const int right = 300 - (bag ? std::min(width, kMaxBagLabel) : width);
  const int cx = std::min(160, (60 + right) / 2);
  const int room = 2 * std::min(cx - 60, right - cx);
  ds::text(ds::width(ds::Type::LargeTitle, line) <= room ? ds::Type::LargeTitle : ds::Type::Title,
           0xFFFFFFu, line, cx, cy, room, middle_center, 0x000000);
  ds::text(ds::Type::Headline, kBelly, label, 308, cy, bag ? kMaxBagLabel : 0, middle_right, 0x000000);
  if (bag) shownBagCaption = {right + 4, captionTop + std::min(0, captionHeight - 44),
                              kWidth - right - 4, std::max(44, captionHeight)};
  if (shownLunch) lunchRow(lunch);
  ds::pageDots(dotsCount, dotsCurrent, 230, true);
}

// Dec 16: leave room for all three marks, even next to New task. Face artwork uses its own status strip.
void listHeader(const ui::Board& board, bool face, Mood mood, uint32_t frame,
                int waiting, int errors, int working, int done) {
  shownListTask = board.taskCount > 0;
  int right = shownListTask ? 208 : 308;
  if (shownListTask) {
    const uint32_t fill = taskDown ? ds::kSep : ds::kVoice;
    canvas.fillRoundRect(216, 6, 96, 32, 16, fill);
    ds::pair(Type::Subhead, "New task", 264, 22, 96, ds::kWater, fill, true);
  }
  const int end = right;
  if (board.muted || board.chimeMode) {
    ds::icon(board.muted ? ds::Icon::Mute : ds::Icon::Chime, right - 14, 6, 14, ds::kLabel2, ds::kBg);
    right -= 18;
  }
  if (board.focus) {
    ds::icon(ds::Icon::Moon, right - 14, 6, 14, ds::kLabel2, ds::kBg);
    right -= 18;
  }
  if (net::remoteConnected()) {
    canvas.drawCircle(right - 7, 13, 6, ds::kLabel2);
    canvas.drawEllipse(right - 7, 13, 3, 6, ds::kLabel2);
    canvas.drawFastHLine(right - 13, 13, 13, ds::kLabel2);
    right -= 18;
  }
  if (right != end) right -= 4;
  const String clock = clockLabel(clockSeconds);
  int x = 12;
  if (!clock.isEmpty()) {
    ds::line(Type::Caption, ds::kLabel2, clock, x, 33, 56);
    x += ds::width(Type::Caption, clock) + 12;
  }
  const auto count = [&](int n, const char* word) {
    if (!n) return;
    const String label = String(n) + word;
    ds::line(Type::Caption, ds::kLabel2, label, x, 33, end - x);
    x += ds::width(Type::Caption, label) + 8;
  };
  if (!face && !shownListTask && waiting) count(errors, errors == 1 ? " error" : " errors");
  if ((face || !shownListTask) && (waiting || errors)) count(working, " working");
  if (!face && !shownListTask && (waiting || errors || working)) count(done, " done");
  const int cy = x == 12 ? 22 : 13;
  int left = 12;
  if (!face) {
    ui::kit::beaver({12, 4, 24, 18}, mood, false, frame);
    left = 44;
  } else if (waiting || errors || (done && !working)) {
    ds::status(waiting ? ui::RowState::Waiting : errors ? ui::RowState::Error : ui::RowState::Finished,
               20, cy, frame, 16, ds::kBg);
    left = 36;
  }
  String title;
  if (waiting) title = String(waiting) + (waiting == 1 ? " needs you" : " need you");
  else if (errors) title = String(errors) + " hit an error";
  else if (working) title = String(working) + " working";
  else if (done) title = "All done";
  else title = !face && shownListTask ? "No agents running" : "All quiet";
  const int room = right - left;
  if (!listShown && ds::width(Type::Subhead, title) > room) title = "All quiet";
  const Type faceType = ds::width(Type::Title, title) <= room ? Type::Title :
                        ds::width(Type::Headline, title) <= room ? Type::Headline : Type::Subhead;
  namesMoving |= ds::reveal(faceType, ds::kLabel, title, left, cy, room);
}

bool oneProject = false;  // every listed chat names the same project (set by the list before its rows)

void listRow(const ui::BoardRow& row, int i, uint32_t frame, uint32_t extra) {
  const ui::Box b = mainRowBox(i);
  const bool paired = b.width == 148, suggested = !ui::rowSuggestion(row, i).isEmpty();
  const ui::Box end = ui::suggestionEnd(b);
  const int cy = b.y + b.height / 2, step = b.height == 52 ? 10 : 9;
  const int right = paired ? b.x + 140 : suggested ? end.x - 8 : 300;
  const int x = paired ? b.x + 8 : 68;
  const int room = (paired && suggested ? end.x - 4 : right) - x;
  const auto chat = ui::conversation(row);
  // One size for every full row (Dec 16: mixed sizes looked uneven); a long title slides to show the rest.
  const Type face = paired ? Type::Subhead : Type::Headline;
  const uint32_t fill = i == pressedRow ? ds::kSep : ds::kGroup;
  if (i == pressedRow) {
    canvas.setClipRect(b.x, b.y, b.width, b.height);
    ds::group(8, 44, 304, listShown >= 4 ? 176 : 52 * listShown, fill);
    canvas.clearClipRect();
  }
  ds::status(row.state, paired ? b.x + 34 : 24, paired ? b.y + 12 : cy, frame, 16, fill);
  ds::logo(agentLogo(chat.agent), paired ? b.x + 6 : 38, paired ? b.y + 4 : cy - 11, paired ? 16 : 22, fill);
  const String time = rowClock(row, extra);
  const bool cache = cacheEnding(row, extra);
  const int width = ds::width(Type::Caption, time);
  // Every chat in one project (Sahar, Dec 16): the project line says nothing, so a row is one roomy line with its
  // time at the end.
  const bool single = !paired && oneProject;
  namesMoving |= ds::reveal(face, ds::kLabel, chat.title, x, paired ? b.y + 32 : single ? cy : cy - step,
                            single ? room - std::max(width, cache ? 72 : 0) - 8 : room, fill);
  ds::line(Type::Caption, cache ? ds::kOrange : ds::kLabel2, time, right, paired ? b.y + 12 : single ? cy : cy + step,
           paired ? 96 : width, baseline_right, fill);
  if (!paired && !single) {
    String project = plain(row.where);
    project.replace(" / ", "   ");
    namesMoving |= ds::reveal(Type::Caption, ds::kLabel2, project, x, cy + step,
                              room - std::max(width, cache ? 72 : 0) - 8, fill);
  }
  if (suggested) {
    const int ax = end.x + end.width / 2 - 7, ay = paired ? b.y + 32 : cy;
    canvas.fillTriangle(ax, ay, ax + 5, ay - 5, ax + 5, ay + 5, ds::kWater);
    canvas.fillRect(ax + 5, ay - 1, 9, 2, ds::kWater);
    canvas.fillRect(ax + 12, ay - 6, 2, 6, ds::kWater);
  }
}

String reading(const ui::UsageItem& item) {
  return item.value.isEmpty() ? String(item.pct) + "%" : plain(item.value);
}

String shortLabel(const String& label) {
  if (label == "w") return "wk";
  if (label == "Fable") return "F";
  if (label == "month") return "mo";
  return plain(label);
}

// Every agent's readings on one line, as before the polish (Sahar, Dec 16: the rotating footer flickered and made
// him anxious, "I love the previous bar better"). Drawn from x, or only measured when `draw` is false.
int usageItems(const ui::Board& board, int x, int cy, bool draw) {
  const int start = x;
  for (int gi = 0; gi < board.usageCount; ++gi) {
    const auto& group = board.usage[gi];
    if (!group.count) continue;
    if (x != start) x += 10;
    if (draw) ds::logo(group.logo.c_str(), x, cy - 7, 14, ds::kBg);
    x += 18;
    for (int j = 0; j < group.count; ++j) {
      const auto& item = group.items[j];
      const String label = shortLabel(item.label), value = reading(item);
      const int labelW = ds::width(Type::Caption, label), valueW = ds::width(Type::Caption, value);
      if (draw) {
        ds::line(Type::Caption, ds::kLabel2, label, x, cy, labelW);
        ds::line(Type::Caption, ds::usageTone(item.tone, group.stale), value, x + labelW + 3, cy, valueW);
      }
      x += labelW + 3 + valueW + 7;
    }
  }
  return x - start;
}

// The footer: still when it fits, otherwise a slow, steady slide after two still seconds (the old bar's motion).
void usageLine(const ui::Board& board, int cy, int left, int right, uint32_t now) {
  constexpr int kLoopGap = 40;
  constexpr uint32_t kStillMs = 2000, kMsPerPx = 40;
  const int width = listShown ? usageItems(board, 0, cy, false) : 0;
  usageDue.reset();
  if (!width || width <= right - left || ds::still) usageStarted.reset();
  if (!width) return;
  canvas.setClipRect(left, cy - 10, right - left, 20);
  if (width <= right - left || ds::still) {
    usageItems(board, left, cy, true);
  } else {
    if (!usageStarted) usageStarted = now;
    const int period = width + kLoopGap;
    const uint32_t t = (now - *usageStarted) % (kStillMs + period * kMsPerPx);
    const int offset = t < kStillMs ? 0 : static_cast<int>((t - kStillMs) / kMsPerPx);
    usageItems(board, left - offset, cy, true);
    usageItems(board, left - offset + period, cy, true);
    usageDue = now + kStillMs + (offset + 1) * kMsPerPx - t;
  }
  canvas.clearClipRect();
}

void mainLimits(const ui::Board& board) {
  int drawn = 0;
  for (int gi = 0; gi < board.usageCount && drawn < 4; ++gi) {
    const ui::UsageGroup& group = board.usage[gi];
    for (int i = 0; i < group.count && drawn < 4; ++i, ++drawn) {
      if (!drawn) ds::group(8, 52, 304, 144);
      const auto& item = group.items[i];
      const uint32_t ink = ds::usageTone(item.tone, group.stale);
      const int cy = 73 + drawn * 34;
      if (!i) ds::logo(group.logo.c_str(), 16, cy - 11, 22, ds::kGroup);
      String label = plain(item.label);
      if (label == "5h") label = "5 hours";
      else if (label == "wk" || label == "w") label = "Week";
      else if (label == "F") label = "Fable";
      else if (label == "month") label = "Month";
      ds::line(Type::Subhead, ds::kLabel, label, 46, cy, 70, baseline_left, ds::kGroup);
      if (item.value.isEmpty()) ds::bar(120, cy - 2, 128, 4, item.pct, ink);
      ds::line(Type::Subhead, ink, reading(item), 300, cy, item.value.isEmpty() ? 48 : 176, baseline_right, ds::kGroup);
    }
  }
  if (!drawn) ds::line(Type::Body, ds::kLabel2, "No agents are running.", 160, 120, 296, baseline_center);
}

// Between blinks the resting picture only changes when a label or the list times out (Dec 15).
void restUntilChange(uint32_t frame, uint32_t now, const ui::Board& board) {
  if (now / kFrameMs != frame) return;  // already crossed a frame edge while drawing
  const uint32_t untilBlink = kBlinkFrames - 1 - frame % kBlinkFrames;
  uint32_t wait = (frame + (untilBlink ? untilBlink : 1)) * kFrameMs - now;
  if (deltaEffect.start) wait = std::min(wait, kDeltaMs - (now - *deltaEffect.start));
  const uint32_t age = now - board.receivedAt;
  if (listWindow.start) {
    wait = std::min(wait, kListMs - (now - *listWindow.start));
    // Check only the few second boundaries before the next blink, using the same labels as the rows.
    for (uint32_t tick = 1000 - age % 1000; tick < wait; tick += 1000) {
      for (int i = 0; i < board.rowCount; ++i) {
        const auto& row = board.rows[i];
        if (rowClock(row, age / 1000) != rowClock(row, (age + tick) / 1000)) {
          wait = tick;
          break;
        }
      }
    }
  }
  if (clockSeconds >= 0) {
    wait = std::min<uint32_t>(wait, (60 - clockSeconds % 60) * 1000 - age % 1000);
  }
  restUntil = now + wait;
}

Layout mainScreen(Mood mood, uint32_t frame, const ui::Board& board) {
  canvas.fillSprite(ds::kBg);
  namesMoving = false;
  restUntil.reset();
  const uint32_t now = millis();
  const bool hasFace = ui::hasBeaver(board.beaver);
  const bool changed = hasFace && deltaEffect.show(now, kDeltaMs);
  if (hasFace && !listWindow.show(now, kListMs)) {
    const bool chomping = biteEffect.show(now, 1000);
    mood = forcedMood != Mood::Idle ? forcedMood : board.beaver.mood;
    if (mood == Mood::Idle) mood = Mood::Resting;  // USB preview on an older service
    if (chomping) mood = Mood::Chomp;
    listShown = 0;
    canvas.fillSprite(0x000000);
    bigFace(mood, frame, board, changed, now);
    if (mood == Mood::Resting && !fedEffect.start) restUntilChange(frame, now, board);
    return Layout::Face;
  }
  int waiting = 0, errors = 0, working = 0, done = 0;
  for (int i = 0; i < board.rowCount; ++i) {
    switch (board.rows[i].state) {
      case ui::RowState::Waiting:  ++waiting; break;
      case ui::RowState::Error:    ++errors; break;
      case ui::RowState::Working:  ++working; break;
      case ui::RowState::Finished: ++done; break;
    }
  }
  listShown = board.rowCount;
  const bool dense = listShown >= 4;
  listHeader(board, hasFace, mood, frame, waiting, errors, working, done);
  if (!listShown) mainLimits(board);
  else {
    oneProject = listShown > 1 && !plain(board.rows[0].where).isEmpty();
    for (int i = 1; i < listShown && oneProject; ++i) oneProject = plain(board.rows[i].where) == plain(board.rows[0].where);
    ds::group(8, 44, 304, dense ? 176 : 52 * listShown);
    for (int i = 0; i < listShown; ++i) {
      const auto b = mainRowBox(i);
      if (i && b.x == 8) ds::separator(68, b.y, 232);
      if (b.x == 164) canvas.fillRect(156, b.y, 8, b.height, ds::kBg);
      listRow(board.rows[i], i, frame, (now - board.receivedAt) / 1000);
    }
  }
  // In the last 20 pixels the delta stays at the left and the page dots move to the right of the usage line.
  int left = 12;
  if (hasFace && changed) {
    art = {8, 227, 64, 48};
    logPixel(0, 0, 18);
    art = ui::kBeaver;
    const int end = deltaLabel(48, dense ? 230 : 229);
    if (dense) left = end + 8;
  }
  const bool share = dense && board.usageCount && dotsCount > 1;
  const int radius = (dotsCount - 1) * 4 + 3;
  const int center = share ? 308 - radius : 160;
  usageLine(board, dense ? 230 : 208, left, share ? center - radius - 8 : 308, now);
  ds::pageDots(dotsCount, dotsCurrent, 230, false, center);
  if (hasFace && !working && !namesMoving) restUntilChange(frame, now, board);
  return hasFace ? Layout::List : Layout::Board;
}

// Everything that is not the list: listening, what was heard, what the beaver says, no connection, the short card
// after a change. Same system as the main screen.
const ui::Countdown* cartTimer = nullptr;
ui::OrderState orderState = ui::OrderState::Reading;

void connectionScreen(uint32_t frame) {
  const auto trouble = net::trouble();
  const bool joining = trouble == net::Trouble::None, retry = trouble == net::Trouble::WifiFailed;
  const bool wifi = net::wifiConnected();
  if (joining || retry) ds::spinner(160, 60, 10, frame / 2, ds::kWater);
  const char* title = joining ? (wifi ? "Can't reach your Mac" : "Joining Wi-Fi") :
                      retry ? "Can't join Wi-Fi" : trouble == net::Trouble::NoWifi ? "Set up Wi-Fi" : "Set the secret";
  ds::line(Type::Button, ds::kLabel, title, 160, 96, 296, baseline_center);
  int cy = 128;
  const auto instruction = [&](const char* words) {
    ds::line(Type::Body, ds::kLabel2, words, 160, cy, 296, baseline_center);
    cy += 20;
  };
  if (joining) {
    instruction(wifi ? "Is it awake and running Busy Beaver?" : "Trying your saved networks");
  } else {
    if (retry) {
      instruction("Still trying. Check the network name");
      instruction("and password over USB.");
    } else instruction("Connect your Mac with a USB cable.");
    instruction("See USB setup in firmware/README.md.");
    if (trouble != net::Trouble::NoSecret) instruction("Use a 2.4 GHz network.");
  }
}

void stateScreen(Mood mood, const String& text, bool liveText, uint32_t frame, const ui::Board& board) {
  canvas.fillSprite(ds::kBg);
  if (mood == Mood::NoBackend) return connectionScreen(frame);
  ambientHeader(board, mood, frame);
  if (board.cardVisible() && !liveText && mood != Mood::Listening) {
    ui::shownCardId = board.cardId;
    const String agent = ui::taskAgentName(board.cardAgent);
    ds::logo(agentLogo(agent), 12, 56, 22, ds::kBg);
    ds::line(Type::Headline, ds::kLabel2, agent, 42, 67, 266);
    const bool needs = board.cardState == ui::RowState::Waiting, error = board.cardState == ui::RowState::Error;
    const uint32_t color = needs ? ds::kOrange : error ? ds::kRed : ds::kGreen;
    ds::status(board.cardState, 24, 104, frame, 24, ds::kBg);
    ds::line(Type::LargeTitle, color, needs ? "Needs you" : error ? "Hit an error" : "Finished", 44, 104, 264);
    namesMoving |= ds::reveal(Type::Title, ds::kLabel, plain(board.cardTitle), 12, 140, 296, ds::kBg, 3, 24);
    ds::line(Type::Caption, ds::kLabel3, "Tap to dismiss", 160, 218, 296, baseline_center);
    return;
  }
  // Dec 16: the remote Listening mood has no local level. Only a transcript gets "I heard".
  if (text.isEmpty() || mood == Mood::Listening) {
    if (mood == Mood::Thinking) ds::spinner(160, 60, 10, frame / 2, ds::kWater);
    ds::line(Type::Button, mood == Mood::Error ? ds::kRed : ds::kLabel, moodWord(mood), 160, 96, 296, baseline_center);
    return;
  }
  const bool busy = mood == Mood::Thinking;
  const char* label = busy && liveText ? "I heard" : board.food ? (busy ? "Devin is working" : "DevinDash") :
                      busy ? "Working" : mood == Mood::Error ? "Error" : "Busy Beaver";
  ds::line(Type::Subhead, mood == Mood::Error ? ds::kRed : ds::kLabel2, label, 12, 36, 262);
  if (busy) ds::spinner(296, 36, 7, frame / 2, ds::kWater);
  ds::group(12, 52, 296, 152);
  namesMoving |= ds::reveal(Type::Body, ds::kLabel, plain(text), 24, 78, 272, ds::kGroup, 6);
}

// The cart, then the order.
bool ordersTest = false;
const char* const kOnlyReorders = "The Beaver only orders what you had before. Open DoorDash for something new.";

// Dec 16: the tag reserves its own space, including while the method switch is showing.
int testTag(bool test, int cy) {
  if (!test) return 308;
  static const String tag = "Test, no charge";
  const int w = ds::width(Type::Caption, tag) + 16;
  canvas.fillRoundRect(308 - w, cy - 9, w, 18, 9, ds::kOrange);
  ds::line(Type::Caption, ds::kDeep, tag, 300, cy, w - 16, baseline_right, ds::kOrange);
  return 300 - w;
}

void foodHeader(int cy) {
  const int right = testTag(ordersTest, cy);
  const bool failed = !feedbackText.isEmpty();
  ds::line(Type::Caption, failed ? ds::kRed : ds::kLabel2, failed ? feedbackText : String("DevinDash"),
           12, cy, right - 12);
  feedbackText = "";
}

void refusal(const String& question) {
  if (question == kOnlyReorders) {
    ds::line(Type::Body, ds::kLabel, "The Beaver only orders", 12, 82, 296);
    ds::line(Type::Body, ds::kLabel, "what you had before.", 12, 102, 296);
    ds::line(Type::Body, ds::kLabel, "Open DoorDash for", 12, 122, 296);
    ds::line(Type::Body, ds::kLabel, "something new.", 12, 142, 296);
  } else namesMoving |= ds::reveal(Type::Body, ds::kLabel, question, 12, 82, 296, ds::kBg, 5);
}

void cartButtons(bool enabled, uint32_t now, uint32_t holdMs, const String& label) {
  const bool counting = cartTimer && cartTimer->running();
  const ui::Box& order = ui::kHold;
  ds::control(ui::kCancel, Control::Secondary, "Cancel", false, counting || orderState == ui::OrderState::Cancelling,
              false, Type::Button);
  if (counting && cartTimer->index == 0) {
    ui::countdownButton(order, label, *cartTimer, now);
  } else if (ui::cartCut && orderState == ui::OrderState::Replay) {
    // The whole right box replays the reading. Even a long hold here cannot order a cut cart.
    canvas.fillRoundRect(order.x, order.y, order.width, order.height, 16, ds::kGroup);
    ds::line(Type::Subhead, ds::kOrange, "Check all items", 236, 170, 132, baseline_center, ds::kGroup);
    ds::line(Type::Subhead, ds::kOrange, "in DoorDash", 236, 187, 132, baseline_center, ds::kGroup);
    ds::line(Type::Caption, ds::kWater, "Tap to replay total", 236, 207, 132, baseline_center, ds::kGroup);
  } else if (!enabled || counting || orderState == ui::OrderState::Replay) {
    const bool replay = orderState == ui::OrderState::Replay;
    const char* message = ui::cartCut ? "Check all items in DoorDash" : replay ? "Tap to hear the total again" :
                          orderState == ui::OrderState::Sending ? "Sending order..." :
                          orderState == ui::OrderState::Cancelling ? "Cancelling..." : "Wait until you hear the total";
    static String note;
    if (note != message) note = message;
    ds::button(order, note, replay ? ds::kFill : ds::kGroup,
               ui::cartCut ? ds::kOrange : replay ? ds::kLabel : ds::kLabel3, Type::Subhead);
  } else {
    const uint32_t fill = holdMs ? ds::kWaterDown : ds::kWater;
    canvas.fillRoundRect(order.x, order.y, order.width, order.height, 16, fill);
    ds::line(Type::Headline, ds::kDeep, label, 236, 177, 132, baseline_center, fill);
    if (holdMs) ds::bar(176, 200, 120, 6, 100 * holdMs / ui::kConfirmMs, ds::kLabel);
    else ds::line(Type::Subhead, ds::kDeep, "Hold 1.5 s", 236, 201, 132, baseline_center, fill);
  }
}

void cartTotal(const ui::Cart& cart, int cy) {
  const int price = ds::width(Type::Headline, cart.total);
  ds::line(Type::Headline, ds::kLabel, cart.total, 300, cy, price, baseline_right, ds::kGroup);
  ds::line(Type::Body, ds::kLabel2, cart.fulfillment == "delivery" ? "Total with tip" : "Total",
           20, cy, 272 - price, baseline_left, ds::kGroup);
}

// Dec 16: the 50 ms hold frames reuse the same three lines and the same Order decision.
// A change to the Test tag can also change how much of the destination fits up top.
struct CartLayout {
  std::optional<uint32_t> revision;
  int room = 0;
  String place, store, continuation, reference;
  std::array<String, 3> items;
  size_t count = 0;
  bool cut = false;

  // Only spaces separate words for Order. A forced display break (even a newline) must not turn
  // one overwide word into two eligible ones. Measure only as far as the first overflow.
  static bool cutsWord(const String& words, size_t end) {
    if (end >= words.length() || words[end] == ' ') return false;
    size_t start = end;
    while (start && words[start - 1] != ' ') --start;
    ds::font(Type::Subhead);
    const size_t limit = start + canvas.textLength(words.c_str() + start, 281);
    if (limit >= words.length()) return false;
    for (size_t i = start; i <= limit; ++i) if (words[i] == ' ') return false;
    return true;
  }

  void checked(const ui::Cart& cart, bool pickup) {
    const String to = (pickup ? "at " : "to ") + plain(pickup ? cart.pickupFrom : cart.address);
    const auto first = ds::nextLine(Type::Caption, to, room, 0);
    place = first.get(to);
    continuation = to.substring(first.next(to));
    continuation.trim();
    store = plain(cart.reorderOf);
    reference = cart.reorderRef.isEmpty() ? String("Same as last time") : "Same as " + plain(cart.reorderRef);
    if (!continuation.isEmpty()) reference = store + "   " + reference;
    if (!cart.eta.isEmpty()) reference += (pickup ? "   Ready in " : "   Arrives in ") + plain(cart.eta);

    for (const auto& item : cart.reorderItems) {
      if (item.isEmpty()) continue;
      if (count == items.size()) {
        cut = true;
        break;
      }
      const String words = plain(item);
      for (size_t start = 0; start < words.length();) {
        const auto line = ds::nextLine(Type::Subhead, words, 280, start);
        items[count++] = line.get(words);
        start = line.next(words);
        if ((start < words.length() && count == items.size()) || cutsWord(words, line.end)) {
          cut = true;
          return;
        }
      }
    }
  }

  void standalone(const ui::Cart& cart, bool pickup) {
    store = cart.store.isEmpty() ? String("Your cart") : plain(cart.store);
    place = plain(pickup ? cart.pickupFrom : cart.address);
    if (!cart.eta.isEmpty()) reference = (pickup ? "Ready in " : "Arrives in ") + plain(cart.eta);
    String words;
    for (const auto& item : cart.items) {
      if (item.isEmpty()) continue;
      if (words.length()) words += ", ";
      words += plain(item);
    }
    size_t start = 0;
    while (start < words.length() && count + 1 < items.size()) {
      const auto line = ds::nextLine(Type::Body, words, 280, start);
      items[count++] = line.get(words);
      start = line.next(words);
    }
    if (start < words.length()) {
      items[count] = words.substring(start);
      items[count++].replace("\n", " ");
    }
  }
};

const CartLayout& cartLayout(const ui::Cart& cart, int room = 0) {
  static CartLayout layout;
  if (layout.revision != cart.revision || layout.room != room) {
    layout = {};
    layout.revision = cart.revision;
    layout.room = room;
    const bool pickup = cart.fulfillment == "pickup";
    if (ui::orderable(cart)) layout.checked(cart, pickup);
    else layout.standalone(cart, pickup);
  }
  return layout;
}

// A standalone cart can show details but never offers Order.
void cartScreen(const ui::Cart& cart, bool test) {
  const auto& layout = cartLayout(cart);
  canvas.fillSprite(ds::kBg);
  static const String title = "Review your order";
  ds::line(Type::Caption, ds::kLabel2, title, 12, 15, testTag(test, 15) - 12);
  ds::group(8, 32, 304, 144);
  namesMoving |= ds::reveal(Type::Title, ds::kLabel, layout.store, 20, 48, 280, ds::kGroup);
  for (size_t i = 0; i < layout.count; ++i)
    namesMoving |= ds::reveal(Type::Body, ds::kLabel, layout.items[i], 20, 70 + 20 * i, 280, ds::kGroup);
  const int w = ds::width(Type::Caption, layout.reference);
  namesMoving |= ds::reveal(Type::Caption, ds::kLabel2, layout.place, 20, 132, 272 - w, ds::kGroup);
  ds::line(Type::Caption, ds::kLabel2, layout.reference, 300, 132, w, baseline_right, ds::kGroup);
  cartTotal(cart, 156);
  ds::control(ui::kWorkCancel, Control::Secondary, "Cancel");
}

void reorderCartScreen(const ui::Cart& cart, bool enabled, uint32_t now, uint32_t holdMs, bool test) {
  canvas.fillSprite(ds::kBg);
  const bool pickup = cart.fulfillment == "pickup";
  const String method = pickup ? "Pickup" : "Delivery";
  const int pill = ds::width(Type::Subhead, method) + 16;
  canvas.fillRoundRect(12, 5, pill, 20, 10, ds::kVoice);
  ds::line(Type::Subhead, ds::kWater, method, 20, 15, pill - 16, baseline_left, ds::kVoice);
  const int x = 20 + pill, room = testTag(test, 15) - x;
  const auto& layout = cartLayout(cart, room);
  ds::line(Type::Caption, ds::kLabel, layout.place, x, 15, room);
  ds::group(8, 32, 304, 120);
  if (!layout.continuation.isEmpty())
    namesMoving |= ds::reveal(Type::Subhead, ds::kLabel, layout.continuation, 20, 46, 280, ds::kGroup);
  else namesMoving |= ds::reveal(Type::Title, ds::kLabel, layout.store, 20, 46, 280, ds::kGroup);
  for (size_t i = 0; i < layout.count; ++i)
    ds::line(Type::Subhead, ds::kLabel, layout.items[i], 20, 66 + 17 * i, 280, baseline_left, ds::kGroup);
  namesMoving |= ds::reveal(Type::Caption, ds::kLabel2, layout.reference, 20, 118, 280, ds::kGroup);
  cartTotal(cart, 138);
  ui::cartCut = layout.cut;
  cartButtons(enabled && !ui::cartCut, now, holdMs, pickup ? "Order pickup" : "Order delivery");
}

void notReorderScreen(bool test) {
  canvas.fillSprite(ds::kBg);
  ds::line(Type::Caption, ds::kLabel2, "DevinDash", 12, 14, testTag(test, 14) - 12);
  ds::line(Type::Headline, ds::kLabel, "Order again", 12, 34, 296);
  refusal(kOnlyReorders);
  ds::control(ui::kWorkCancel, Control::Secondary, "Cancel");
}

void placedScreen(const ui::Cart& cart, bool dryRun) {
  canvas.fillSprite(ds::kBg);
  const bool pickup = cart.fulfillment == "pickup";
  if (dryRun) testTag(true, 28);
  else {
    canvas.fillArc(160, 36, 22, 19, 0, 360, ds::kGreen);
    ds::icon(ds::Icon::Check, 148, 24, 24, ds::kGreen, ds::kBg);
  }
  ds::line(Type::LargeTitle, ds::kLabel, dryRun ? "Nothing ordered" : "Ordered", 160, 80, 296, baseline_center);
  const String store = plain(cart.store);
  const int price = ds::width(Type::Subhead, cart.total);
  const int gap = price && store.length() ? 8 : 0;
  const int w = std::min(296 - price - gap, ds::width(Type::Subhead, store));
  const int start = 160 - (w + gap + price) / 2;
  namesMoving |= ds::reveal(Type::Subhead, ds::kLabel2, store, start, 108, w);
  ds::line(Type::Subhead, ds::kLabel, cart.total, start + w + gap, 108, price);
  if (dryRun) {
    ds::line(Type::Body, ds::kLabel2, "You were not charged.", 160, 156, 296, baseline_center);
    return;
  }
  // "30-40 min" -> an arrival window on the clock and a bar that fills on its own. Big and centered, no box: a box
  // around one line read like a text field (Dec 4).
  int lo = 0, hi = 0;
  sscanf(plain(cart.eta).c_str(), "%d%*[^0-9]%d", &lo, &hi);
  if (!hi) hi = lo;
  const uint32_t gone = (millis() - cart.orderedAt) / 1000;
  const int32_t placed = cart.orderedClock;
  const bool window = hi > 0 && placed >= 0;
  const char* head = window ? (pickup ? "Ready around" : "Arrives around") :
                     cart.eta.length() ? (pickup ? "Ready in" : "Arrives in") : (pickup ? "For pickup" : "On its way");
  ds::line(Type::Caption, ds::kLabel2, head, 160, 132, 296, baseline_center);
  String eta = plain(cart.eta);
  if (window) {
    eta = clockLabel(placed + lo * 60);
    if (lo != hi) eta += " - " + clockLabel(placed + hi * 60);
    ds::bar(48, 178, 224, 6, std::min<uint32_t>(100, gone * 100 / (hi * 60)), ds::kWater);
    ds::line(Type::Caption, ds::kLabel2, "Ordered " + clockLabel(placed), 160, 196, 296, baseline_center);
  }
  ds::line(Type::LargeTitle, ds::kLabel, eta, 160, 156, 296, baseline_center);
  const String where = !pickup ? String("See the courier and map in DoorDash.") :
                       cart.pickupFrom.isEmpty() ? String("Pick it up at the store.") : "Pick it up at " + plain(cart.pickupFrom);
  const int x = std::max(12, 160 - ds::width(Type::Caption, where) / 2);
  namesMoving |= ds::reveal(Type::Caption, ds::kLabel2, where, x, 218, 308 - x);
}
}  // namespace

void ui::begin() {
  M5.Display.setBrightness(kBrightness);
  lastActivity = millis();
  canvas.setColorDepth(16);
  canvas.setPsram(true);
  canvasReady = canvas.createSprite(kWidth, kHeight) != nullptr;
  if (!canvasReady) {
    M5.Display.fillScreen(TFT_BLACK);
    M5.Display.drawString("Display buffer unavailable", 12, 12);
    Serial.println("[bb] canvas allocation failed");
  }
}

void ui::activity(uint32_t now) {
  lastActivity = now;
  if (dimmed && !night) {
    dimmed = false;
    M5.Display.setBrightness(kBrightness);
  }
}

void ui::pollPower(uint32_t now) {
  if (now - lastPowerCheck < 1000) return;
  lastPowerCheck = now;
  const bool onBattery = M5.Power.getVBUSVoltage() == 0;
  const bool dim = night || (onBattery && now - lastActivity >= kDimMs);
  if (dim != dimmed) {
    dimmed = dim;
    M5.Display.setBrightness(dim ? kDimBrightness : kBrightness);
  }
}

void ui::setNight(bool on) {
  if (on == night) return;
  night = on;
  dimmed = on;  // waking restores full light; pollPower dims again later if the battery rule says so
  M5.Display.setBrightness(on ? kDimBrightness : kBrightness);
}

namespace {
uint8_t pageCount = 0, pageCurrent = 0;
}

void ui::setPageDots(uint8_t count, uint8_t current) {
  pageCount = count;
  pageCurrent = current;
}

bool ui::draw(Mood mood, const String& text, const Cart& cart, bool dryRun,
              bool canConfirm, uint32_t holdMs, const Board& board, bool liveText, bool macAsleep) {
  namesMoving = false;
  if (!canvasReady) return false;
  const uint32_t frame = millis() / kFrameMs;
  Layout layout = Layout::Other;
  if (mood == Mood::Confirm) {
    // Match the touch path even if the cart arrives before the food screen (Dec 15).
    if (orderable(cart)) reorderCartScreen(cart, canConfirm, millis(), holdMs, ordersTest || dryRun);
    else if (!cart.reorderOf.isEmpty() || (board.food && !board.show)) notReorderScreen(ordersTest || dryRun);
    else cartScreen(cart, ordersTest || dryRun);
  } else if (mood == Mood::Ordered) {
    placedScreen(cart, ordersTest || dryRun);
  } else if (board.show && mood != Mood::NoBackend && !liveText && !board.cardVisible() && mood != Mood::Listening) {
    dotsCount = pageCount;
    dotsCurrent = pageCurrent;
    layout = mainScreen(mood, frame, board);
  } else if (mood == Mood::NoBackend && macAsleep && net::wifiConnected() && net::trouble() == net::Trouble::None) {
    canvas.fillSprite(ds::kBg);
    boardBeaver({32, 0, 256, 192}, Mood::Asleep, frame);
    ds::line(Type::LargeTitle, ds::kLabel, "Mac asleep", 160, 216, 296, baseline_center);
    layout = Layout::MacAsleep;
  } else stateScreen(mood, text, liveText, frame, board);
  pushFrame(layout);
  M5.Display.waitDMA();
  return true;
}

// ---- The pieces the idle views share with the lab screen (ui_kit.h) ----
static_assert(ui::kit::kLog == kLog && ui::kit::kDarkLog == kDarkLog &&
              ui::kit::kLightLog == kLightLog && ui::kit::kFrameMs == kFrameMs);

M5Canvas& ui::kit::canvas() { return ::canvas; }
bool ui::kit::ready() { return canvasReady; }

#ifdef BEAVER_DEV_CONSOLE
void ui::shot() {
  // The last frame drawn, as raw RGB565 (the sprite's own byte order), for scripts/screen_shot.py: a header line with
  // the size, the bytes, then an end line. Lab tool for the test page and the post; the screen does not change.
  if (!canvasReady) {
    Serial.println("[bb] shot: no screen yet");
    return;
  }
  const size_t bytes = static_cast<size_t>(kWidth) * kHeight * 2;
  const uint8_t* data = static_cast<const uint8_t*>(canvas.getBuffer());
  Serial.setTxTimeoutMs(200);  // the screenshot script is reading; if it stops, give up long before the watchdog
  Serial.printf("[bb] SHOT %d %d %u\n", kWidth, kHeight, static_cast<unsigned>(bytes));
  for (size_t i = 0; i < bytes; i += 1024) {
    const size_t n = std::min<size_t>(1024, bytes - i);
    if (Serial.write(data + i, n) < n) break;  // the reader went away (Codex, Dec 4)
  }
  Serial.flush();
  Serial.println();
  Serial.println("[bb] SHOT END");
  Serial.setTxTimeoutMs(0);  // back to never waiting (setup)
}
#endif

ui::Box ui::rowBox(int i) {
  return shownLayout == Layout::List || shownLayout == Layout::Board ? mainRowBox(i) : Box{};
}

ui::Box ui::suggestionEnd(const Box& row) {
  const int width = row.width == 148 ? 44 : 48;
  return {row.x + row.width - width, row.y, width, row.height};
}

void ui::setBoardPress(int row, bool newTask) {
  pressedRow = row;
  taskDown = newTask;
}

void ui::setClock(int32_t secondsOfDay) { clockSeconds = secondsOfDay; }

void ui::setCartCountdown(const Countdown* timer) { cartTimer = timer; }

void ui::setOrderState(OrderState state) { orderState = state; }

void ui::feedback(const String& message, bool live) {
  feedbackText = message;
  liveMark = live;
}

namespace {
const String kUndoHint = "Tap anywhere to undo";

String identity(const String& agent, const String& key) {
  // Dec 16: "where" is a project. Only the author or a recognized legacy key names the recipient.
  if (agent == "claude" || agent == "Claude") return "Claude Code";
  if (agent == "devin") return "Devin";
  if (agent == "codex") return "Codex";
  if (agent == "antigravity") return "Antigravity";
  if (!agent.isEmpty()) return plain(agent);
  if (key.startsWith("claude:")) return "Claude Code";
  if (key.startsWith("codex:")) return "Codex";
  if (key.startsWith("devin:")) return "Devin";
  if (key.startsWith("antigravity:")) return "Antigravity";
  return "Agent";
}

void header(const ui::Conversation& h, const String& tag = {}, uint32_t color = ds::kLabel2,
            const ui::RowState* state = nullptr, bool later = false, bool guarded = false) {
  ds::logo(agentLogo(h.agent), 12, 11, 22, ds::kBg);
  const int room = h.reserveLater ? 182 : 266;
  int end = later ? 224 : 308;
  if (later) {
    ds::control(ui::laterButton(), Control::Utility, "Later", false, guarded);
  }
  if (!feedbackText.isEmpty()) {
    const int w = std::min(end - 42 - 8 - 50, ds::width(Type::Caption, feedbackText) + 16);
    canvas.fillRoundRect(end - w, 2, w, 20, 10, ds::kGroup);
    ds::line(Type::Caption, ds::kRed, feedbackText, end - 8, 12, w - 16, baseline_right, ds::kGroup);
    feedbackText = "";
    end -= w + 8;
  } else if (!tag.isEmpty()) {
    const int w = std::min(end - 42 - 8 - 50, ds::width(Type::Caption, tag) + 16 + (state ? 16 : 0));
    const int left = end - w;
    canvas.fillRoundRect(left, 2, w, 20, 10, ds::kGroup);
    if (state) {
      if (*state == ui::RowState::Waiting) ds::line(Type::Subhead, color, "!", left + 12, 12, 12, baseline_center, ds::kGroup);
      else if (*state == ui::RowState::Working) canvas.fillArc(left + 12, 12, 5, 3, 15, 310, color);
      else ds::icon(*state == ui::RowState::Finished ? ds::Icon::Check : ds::Icon::Cross, left + 5, 5, 14, color, ds::kGroup);
    }
    ds::line(Type::Caption, color, tag, end - 8, 12, w - 16 - (state ? 16 : 0), baseline_right, ds::kGroup);
    end = left - 8;
  }
  ds::line(Type::Caption, ds::kLabel2, h.agent, 42, 12, end - 42);
  const Type face = h.large && ds::width(Type::Title, h.title) <= room ? Type::Title
                  : ds::width(Type::Headline, h.title) <= room ? Type::Headline : Type::Subhead;
  namesMoving |= ds::marquee(face, ds::kLabel, h.title, 42, ds::baseline(face, 31), room, baseline_left, ds::kBg, millis());
}

void talkButton(const ui::Box& b, const String& label, bool pressed, bool dim, bool primary = false) {
  if (net::remoteConnected()) {
    ds::control(b, Control::Unavailable, b.width >= 180 ? "Mic needs local Wi-Fi" : "Mic off", false, true, false, Type::Subhead);
    return;
  }
  ds::control(b, primary ? Control::Primary : Control::Voice, label, pressed, dim, true);
}

void voiceDisc(ui::VoicePhase phase, uint32_t now, bool live = false) {
  const bool listening = phase == ui::VoicePhase::Listening, writing = phase == ui::VoicePhase::Writing;
  const uint32_t bg = listening ? ds::kWater : ds::kVoice;
  canvas.fillRoundRect(128, 56, 64, 64, 32, bg);
  ds::mic(160, 88, true, listening ? ds::kDeep : writing ? ds::kLabel3 : ds::kWater, bg);
  if (writing) {
    const int start = (now / 250 % 8) * 45;
    canvas.fillArc(160, 88, 30, 27, start, start + 100, ds::kWater);
  } else if (listening) {
    const int level = audio::recordedLevel(now);
    if (level < 0) return;
    for (int i = 0; i < 3; ++i) {
      const int height = 6 + (14 + 12 * i) * level / 100;
      for (int x : {90 + 12 * i, 230 - 12 * i})
        canvas.fillRoundRect(x - 3, 88 - height / 2, 6, height, 3, level ? ds::kWater : ds::kLabel3);
    }
  } else if (live) canvas.fillCircle(181, 88, 3, ds::kWater);
}

void centerLine(Type type, const String& text, int cy, uint32_t color = ds::kLabel2, uint32_t bg = ds::kBg) {
  ds::line(type, color, text, 160, cy, 296, baseline_center, bg);
}
}  // namespace

ui::Conversation ui::conversation(const BoardRow& row) {
  return {identity(row.agent, row.key), plain(row.title.isEmpty() ? row.tag : row.title), false, row.detail.isEmpty()};
}

ui::Conversation ui::conversation(const Choice& c) {
  String title = plain(c.title);
  if (c.compact && title.startsWith("Your words for ")) title.remove(0, 15);
  else if (c.compact && title == "Your words") title = "";
  if (taskCard(c.id) && title.startsWith("New task - ")) title.remove(0, 11);
  return {identity(c.agent, c.key), title, canLater(c)};
}

bool ui::drawVoice(const Conversation& h, VoicePhase phase, uint32_t now, bool review, bool replacing, bool example, bool live) {
  if (!canvasReady) return false;
  namesMoving = false;
  canvas.fillSprite(ds::kBg);
  header(h, replacing && phase == VoicePhase::Ready ? "Replaces this draft" : "");
  ds::group(kVoiceField.x, kVoiceField.y, kVoiceField.width, kVoiceField.height);
  voiceDisc(phase, now, live);
  const char* release = review ? "Release to review" : "Release when done";
  if (phase == VoicePhase::Writing) {
    centerLine(Type::Title, "Writing down what you said", 138, ds::kLabel, ds::kGroup);
  } else if (phase == VoicePhase::Listening) {
    centerLine(Type::Button, "Listening", 138, ds::kLabel, ds::kGroup);
    centerLine(Type::Subhead, release, 168);
    const int used = audio::recordedPercent();
    const uint32_t color = used >= 80 ? ds::kOrange : ds::kWater;
    canvas.fillRoundRect(60, 190, 200, 6, 3, ds::kSep);
    if (used > 0) canvas.fillRoundRect(60, 190, 2 * used, 6, std::min(3, used), color);
    centerLine(Type::Caption, used >= 80 ? "Almost at 15 seconds" : "Up to 15 seconds", 214,
               used >= 80 ? ds::kOrange : ds::kLabel2);
  } else {
    centerLine(Type::Title, "Hold anywhere to talk", 138, ds::kLabel, ds::kGroup);
    if (example) {
      centerLine(Type::Subhead, "Investigate why signup emails bounce", 168);
      centerLine(Type::Caption, release, 200);
      centerLine(Type::Caption, "Tap to go back", 218);
    } else {
      centerLine(Type::Subhead, release, 168);
      centerLine(Type::Caption, "Tap anywhere to go back", 208);
    }
  }
  pushFrame();
  M5.Display.waitDMA();
  return true;
}

ui::Box ui::menuButton() {
  if (shownLayout != Layout::List && shownLayout != Layout::Board) return {};
  return {0, 0, shownListTask ? kTaskHit.x : ds::kW, 44};
}

ui::Box ui::newTaskButton() {
  return (shownLayout == Layout::List || shownLayout == Layout::Board) && shownListTask ? kTaskHit : Box{};
}

ui::Box ui::taskCloseButton() { return laterButton(); }

ui::Box ui::taskAgentButton(int i, int count) {
  if (i < 0 || i >= count) return Box{};
  if (count >= 4) return Box{12, 48 + 47 * i, 296, 41};
  return Box{12, 72 + 56 * i, 296, 48};
}

String ui::taskAgentName(const String& agent) { return identity(agent, ""); }

bool ui::drawNewTask(const Board& board, int8_t pressed) {
  namesMoving = false;
  if (!canvasReady) return false;
  canvas.fillSprite(ds::kBg);
  ds::line(Type::Button, ds::kLabel, "New task", 12, 22, 212);
  ds::control(taskCloseButton(), Control::Utility, "Close");
  const bool off = net::remoteConnected();
  ds::line(Type::Body, ds::kLabel2, off ? "Mic needs local Wi-Fi" : "Who should do it?", 12, 56, 296);
  for (int i = 0; i < board.taskCount; ++i) {
    const auto b = taskAgentButton(i, board.taskCount);
    const int cy = b.y + b.height / 2;
    const uint32_t fill = off ? ds::kGroup : pressed == i ? ds::kWater : ds::kVoice;
    const uint32_t ink = off ? ds::kLabel3 : pressed == i ? ds::kDeep : ds::kWater;
    canvas.fillRoundRect(b.x, b.y, b.width, b.height, 12, fill);
    ds::logo(board.tasks[i].c_str(), 24, cy - 11, 22, fill);
    ds::line(Type::Title, ink, taskAgentName(board.tasks[i]), 56, cy, 212, baseline_left, fill);
    ds::mic(284, cy, false, ink, fill);
  }
  pushFrame();
  M5.Display.waitDMA();
  return true;
}

namespace {
void undoRing(int x, int cy, const ui::Countdown& timer, uint32_t now, uint32_t bg = ds::kGroup) {
  ds::ring(x, cy, 13, 3, timer.left(now), ds::kOrange, ds::kSep);
  const uint32_t left = timer.durationMs - std::min(timer.durationMs, now - timer.startedAt);
  ds::line(Type::Subhead, ds::kOrange, String((left + 999) / 1000), x, cy, 18, baseline_center, bg);
}

struct Suggestion {
  Type type = Type::Caption;
  String source;
  std::vector<ds::Line> lines;
  std::array<String, 3> visible;
  int height = 0, width = 0;

  void update(const String& value, int room) {
    if (width == room && source == value) return;
    source = value;
    width = room;
    height = 0;
    if (!ui::validSuggestion(value.c_str(), value.length())) return;
    const String quoted = "\"" + value + "\"";
    for (Type face : {Type::Headline, Type::Subhead, Type::Caption}) {
      lines = ds::wrap(face, quoted, width - 64, false, 2);
      if (!lines.empty() && lines.back().next(quoted) == quoted.length()) {
        type = face;
        height = 44;
        break;
      }
    }
    if (!height) {
      // Pack all 60 printable ASCII characters before offering Send. Only the arrow takes room here.
      type = Type::Caption;
      ds::font(type);
      lines.clear();
      for (size_t start = 0; start < quoted.length();) {
        const size_t n = canvas.textLength(quoted.c_str() + start, width - 28 + 1);
        if (!n || lines.size() == visible.size()) return;
        lines.push_back({start, start + n});
        start += n;
      }
      height = 48;
    }
    for (size_t i = 0; i < lines.size(); ++i) visible[i] = lines[i].get(quoted);
  }

  void draw(const ui::Box& b, const ui::Countdown& timer, bool dim, bool down = false, bool sent = false) const {
    const bool undo = timer.index == ui::kSuggestion;
    const bool wide = height == 48;
    const int cy = b.y + b.height / 2;
    const uint32_t fill = dim || undo || sent ? ds::kGroup : down ? ds::kSep : ds::kFill;
    const uint32_t ink = undo ? ds::kOrange : dim ? ds::kLabel3 : ds::kWater;
    canvas.fillRoundRect(b.x, b.y, b.width, b.height, 12, fill);
    if (sent) {
      centerLine(Type::Headline, "Sending...", cy, ds::kLabel, fill);
      return;
    }
    if (wide) {
      canvas.fillRect(18, cy - 1, 12, 2, ink);
      canvas.fillTriangle(24, cy - 6, 30, cy, 24, cy + 6, ink);
    } else {
      ds::line(Type::Subhead, ink, "Send", 20, cy, 40, baseline_left, fill);
    }
    const int step = wide ? 16 : 18;
    const int top = cy - (int(lines.size()) - 1) * step / 2;
    for (int i = 0; i < int(lines.size()); ++i)
      ds::line(type, dim && !undo ? ds::kLabel3 : ds::kLabel, visible[i], wide ? 36 : 68, top + i * step,
               width - (wide ? 28 : 64), baseline_left, fill);
  }
};

void undoHint(int cy, const ui::Countdown& timer, uint32_t now, bool ring) {
  if (ring) {
    const int left = 160 - (35 + ds::width(Type::Subhead, kUndoHint)) / 2;
    undoRing(left + 13, cy, timer, now, ds::kBg);
    ds::line(Type::Subhead, ds::kLabel2, kUndoHint, left + 35, cy, 200);
  } else centerLine(Type::Subhead, kUndoHint, cy);
}

void details(const String& value, Type face, int first, int step, int count) {
  namesMoving |= ds::reveal(face, ds::kLabel, plain(value), 12, first, 296, ds::kBg, count, step);
}
}  // namespace

ui::Box ui::panelButton(int i, bool hideable) {
  if (i == 0) return {12, 132, 296, 44};
  if (!hideable) return i == 1 ? Box{12, 184, 144, 44} : i == 3 ? Box{164, 184, 144, 44} : Box{};
  return i == 1 ? Box{12, 184, 112, 44} : i == 2 ? Box{132, 184, 84, 44} : i == 3 ? Box{224, 184, 84, 44} : Box{};
}

bool ui::drawRowPanel(const BoardRow& row, const String& suggestion, uint32_t receivedAt, int8_t pressed, uint32_t now,
                      const Countdown& timer, Box& suggestionBox, const Conversation* writing) {
  namesMoving = false;
  if (!canvasReady) return false;
  canvas.fillSprite(ds::kBg);
  static Suggestion reply;
  reply.update(suggestion, 296);
  suggestionBox = reply.height ? Box{12, 128 - reply.height, 296, reply.height} : Box{};
  const bool waiting = row.state == RowState::Waiting && !row.detail.isEmpty();
  if (writing) {
    header(*writing, "Writing...");
    if (reply.height) {
      ds::pair(Type::Headline, "Writing down what you said", 160, 62, 284, ds::kLabel2, ds::kBg);
    } else {
      ds::group(12, 48, 296, 76);
      voiceDisc(VoicePhase::Writing, now);
    }
  } else {
    const char* status = row.state == RowState::Waiting ? "Needs you" : row.state == RowState::Error ? "Hit an error"
                       : row.state == RowState::Finished ? "Finished" : "Working";
    const uint32_t color = row.state == RowState::Waiting ? ds::kOrange : row.state == RowState::Error ? ds::kRed
                         : row.state == RowState::Finished ? ds::kGreen : ds::kLabel2;
    header(conversation(row), String(status) + "  " + rowTime(row, row.age + (now - receivedAt) / 1000), color, &row.state);
    const String detail = row.detail.isEmpty() && row.state == RowState::Working ? String("Working on it.") : row.detail;
    const int step = reply.height == 48 ? 17 : 18;
    if (waiting) {
      if (reply.height) details(detail, Type::Subhead, 53, step, 2);
      else details(detail, Type::Body, 56, 19, 4);
    } else {
      const int cy = reply.height ? 53 : 62;
      const Type face = reply.height ? Type::Subhead : Type::Body;
      namesMoving |= ds::marquee(face, ds::kLabel2, plain(row.where), 12, ds::baseline(face, cy), 296, baseline_left, ds::kBg, now);
      details(detail, face, reply.height ? 53 + step : 84, 20, reply.height ? 1 : 2);
    }
  }
  const bool hideable = row.state != RowState::Working;
  if (reply.height) reply.draw(suggestionBox, timer, timer.running());
  if (timer.index == kSuggestion) undoHint(154, timer, now, true);
  else talkButton(panelButton(0, hideable), "Hold to reply", pressed == 0, timer.running(), true);
  const char* labels[4] = {"", "Open on Mac", "Hide", "Close"};
  for (int i = 1; i < 4; ++i)
    ds::control(panelButton(i, hideable), Control::Quiet, labels[i], pressed == i, timer.running());
  pushFrame();
  M5.Display.waitDMA();
  return true;
}

// The control center and food menus have their own rows.
namespace {
struct Tile {
  String name;
  bool on;
  ds::Icon icon;
};

Tile tileFor(const String& label) {
  if (label.startsWith("Focus")) return {"Focus", label == "Focus off", ds::Icon::Moon};
  if (label == "Sound: Talk") return {"Talk", false, ds::Icon::Speaker};
  if (label == "Sound: Chime") return {"Chime", true, ds::Icon::Chime};
  if (label == "Sound: Silent") return {"Silent", true, ds::Icon::Mute};
  if (label == "Mute" || label == "Unmute") return {"Mute", label == "Unmute", ds::Icon::Mute};
  if (label.startsWith("Quiet")) return {"Quiet alerts", false, ds::Icon::Bell};
  if (label.startsWith("What")) return {"What did I miss", false, ds::Icon::List};
  if (label == "Limits" || label == "Usage") return {"Usage", false, ds::Icon::Gauge};
  if (label == "Home") return {"Home", false, ds::Icon::Home};
  // Volume (Dec 15): a level, not something switched on, so the tile never lights (Sahar: the color was confusing).
  // Its bars and its name say the level.
  if (label == "Volume: High") return {"Volume\nhigh", false, ds::Icon::VolumeHigh};
  if (label == "Volume: Mid") return {"Volume\nmedium", false, ds::Icon::VolumeMid};
  if (label == "Volume: Low") return {"Volume\nlow", false, ds::Icon::VolumeLow};
  return {label, false, ds::Icon::Bag};
}

uint32_t secondsLeft(const ui::Countdown& t, uint32_t now) {
  return (t.durationMs - std::min(t.durationMs, now - t.startedAt) + 999) / 1000;
}

void controlCenter(const ui::Choice& c, uint32_t now) {
  ds::grabber();
  ds::line(Type::Button, ds::kLabel, "Control Center", 12, 22, 296);
  for (int i = 0; i < c.count; ++i) {
    const auto b = ui::choiceButton(c, i);
    if (c.countdown.index == i) {
      ui::countdownButton(b, c.options[i], c.countdown, now);
      continue;
    }
    const Tile t = tileFor(c.options[i]);
    const int cx = b.x + b.width / 2, cy = b.height == 112 ? 144 : b.y + 57;
    const int iconY = b.height == 112 ? 100 : b.y + 24;
    const uint32_t fill = c.pressed == i ? ds::kSep : t.on ? ds::kVoice : ds::kFill;
    const uint32_t ink = c.countdown.running() ? ds::kLabel3 : t.on ? ds::kWater : ds::kLabel;
    ds::group(b.x, b.y, b.width, b.height, fill);
    ds::icon(t.icon, cx - 12, iconY - 12, 24, ink, fill);
    const int room = b.width - 12;
    const String name = plain(t.name);
    const auto lines = ds::wrap(Type::Subhead, name, room, false, 2);
    if (!lines.empty() && lines.back().next(name) < name.length()) {
      namesMoving |= ds::reveal(Type::Subhead, ink, t.name, b.x + 6, cy, room, fill);
    } else {
      for (int j = 0; j < int(lines.size()); ++j)
        ds::line(Type::Subhead, ink, lines[j].get(name), cx, cy + (lines.size() == 2 ? 18 * j - 9 : 0), room, baseline_center, fill);
    }
  }
}

int orderCount(const ui::Choice& c) {
  return c.count - (c.count && c.options[c.count - 1] == "Not now");
}

String durationLabel(uint32_t seconds) {
  char clock[16];
  snprintf(clock, sizeof clock, "%lu:%02lu", (unsigned long)(seconds / 60), (unsigned long)(seconds % 60));
  return clock;
}

void methodSwitch(const String& method) {
  for (int i = 0; i < 2; ++i) {
    const auto b = ui::methodSegment(i);
    const bool on = method == ui::kMethods[i];
    const uint32_t fill = on ? ds::kVoice : ds::kFill, ink = on ? ds::kWater : ds::kLabel;
    const String name = i ? "Delivery" : "Pickup";
    const int x = b.x + (b.width - ds::width(Type::Headline, name) - (on ? 24 : 0)) / 2;
    canvas.fillRoundRect(b.x, b.y + 4, b.width, b.height - 8, 18, fill);
    if (on) ds::icon(ds::Icon::Check, x, 33, 18, ink, fill);
    ds::line(Type::Headline, ink, name, x + (on ? 24 : 0), 42, 100, baseline_left, fill);
  }
}

// The caption under a past order's price once its method is known (Dec 9): {method} is "Pickup" or "Delivery", {date}
// when it was ordered ("Nov 21"); with no date, the method alone. One constant holds the wording, so its variants can be
// rendered on the device for Sahar to pick. With no method the caption stays "paid Nov 21".
const char* const kRowCaption = "{method}   {date}";

String rowCaption(const String& method, const String& date) {
  // "paid Nov 21": what you paid then, so the cart's total with tip and fees does not read as a rise (Codex review,
  // Dec 5; before: "last: Nov 21", and before that "last time:").
  if (method.isEmpty()) return date.isEmpty() ? String() : "paid " + plain(date);
  const String word = method == "pickup" ? "Pickup" : "Delivery";
  if (date.isEmpty()) return word;
  String caption = kRowCaption;
  caption.replace("{method}", word);
  caption.replace("{date}", plain(date));
  return caption;
}

// Dec 16: clip the group's fill to this band. The restaurant and full price stay put through method and undo.
void pastOrder(const ui::Choice& c, int i, const ui::Box& b, bool dim, uint32_t now) {
  const bool pending = c.pendingRow == i, counting = c.countdown.index == i;
  const uint32_t fill = c.pressed == i ? ds::kSep : pending ? ds::kVoice : ds::kGroup;
  const uint32_t ink = dim ? ds::kLabel3 : ds::kLabel;
  canvas.setClipRect(b.x, b.y, b.width, b.height);
  ds::group(b.x, 64, b.width, orderCount(c) * b.height, fill);
  canvas.clearClipRect();
  if (i) ds::separator(20, b.y, 280);
  const int priceW = ds::width(Type::Headline, c.prices[i]);
  ds::line(Type::Headline, ink, c.prices[i], 300, b.y + 12, priceW, baseline_right, fill);
  namesMoving |= ds::reveal(Type::Headline, ink, plain(c.options[i]), 20, b.y + 12, 272 - priceW, fill);
  const int cy = b.y + 31;
  if (pending || counting || c.sent == i) {
    const String method = c.method == "pickup" ? "Pickup" : "Delivery";
    const String note = pending ? String("Pickup or delivery?") : counting ?
        method + "   " + String(secondsLeft(c.countdown, now)) + " s   Tap to undo" : "Sending...";
    ds::line(Type::Subhead, counting ? ds::kOrange : ds::kWater, note, 20, cy, 280, baseline_left, fill);
    return;
  }
  const String caption = rowCaption(c.methods[i], c.dates[i]);
  const int w = std::min(132, ds::width(Type::Caption, caption));
  const uint32_t muted = dim ? ds::kLabel3 : ds::kLabel2;
  namesMoving |= ds::reveal(Type::Caption, muted, caption, 300 - w, cy, w, fill);
  const int lines = b.height == 44 ? 1 : b.height == 64 ? 2 : 4;
  namesMoving |= ds::reveal(Type::Caption, muted, plain(c.details[i]), 20, cy, w ? 272 - w : 280, fill, lines, 18);
}

void pricedItem(const ui::Choice& c, int i, const ui::Box& b, bool dim, uint32_t now) {
  const bool counting = c.countdown.index == i;
  const uint32_t fill = c.pressed == i ? ds::kSep : dim || counting ? ds::kGroup : ds::kFill;
  const uint32_t ink = counting ? ds::kOrange : dim ? ds::kLabel3 : ds::kLabel;
  const int cy = b.y + b.height / 2;
  canvas.fillRoundRect(b.x, b.y + 2, b.width, b.height - 4, 12, fill);
  const int priceW = ds::width(Type::Headline, c.prices[i]);
  ds::line(Type::Headline, ink, c.prices[i], 296, cy, priceW, baseline_right, fill);
  if (counting) undoRing(37, cy, c.countdown, now, fill);
  const int x = counting ? 58 : 24, room = 288 - x - priceW;
  const String name = c.sent == i ? String("Sending...") : plain(c.options[i]);
  const bool two = ds::width(Type::Headline, name) > room;
  namesMoving |= ds::reveal(two ? Type::Subhead : Type::Headline, ink, name, x, cy - (two ? 9 : 0), room, fill, 2, 18);
}
}  // namespace

int ui::textPages = 1;

ui::Box ui::pageTextBox(const Choice& c) { return c.reading; }

bool approves(const ui::Choice& c, int i) {
  return !c.compact && !c.instant && !c.dismissable && !c.food && !c.reorder && i >= 0 && i < c.count &&
         !ui::lowRisk(c, c.options[i]) && c.options[i] != "No";
}

ui::Box ui::choiceButton(const Choice& c, int i) {
  if (i == kSuggestion) return c.suggestionBox;
  if (i < 0 || i >= int(c.buttons.size())) return {};
  if (c.dismissable) {
    if (i >= c.count) return {};
    if (c.count == 1) return {88, 64, 144, 112};
    if (c.count == 2) return {12 + 152 * i, 64, 144, 112};
    if (c.count == 3) return {12 + 100 * i, 64, 96, 112};
    if (c.count == 4) return {12 + (i % 2) * 152, 48 + (i / 2) * 92, 144, 84};
    if (c.count == 5 && i >= 3) return {12 + (i - 3) * 152, 140, 144, 84};
    return {12 + (i % 3) * 100, 48 + (i / 3) * 92, 96, 84};
  }
  if (c.reorder) {
    if (i >= c.count) return {};
    const int rows = orderCount(c);
    if (i == rows) return {12, 196, 296, 44};
    if (i >= 3) return {};
    const int h = rows == 1 ? 104 : rows == 2 ? 64 : 44;
    return {8, 64 + i * h, 304, h};
  }
  if (c.food && i < 4 && i < c.count + int(c.other)) return {12, 56 + i * 44, 296, 44};
  return c.buttons[i];
}

ui::Box ui::laterButton() { return {232, 0, 88, 44}; }

const char* const ui::kMethods[2] = {"pickup", "delivery"};
ui::Box ui::methodSegment(int i) { return {12 + 152 * i, 20, 144, 44}; }

namespace {
bool ringFits(const ui::Box& b, const String& label) {
  return ds::width(Type::Headline, label) + 35 <= b.width - 12;
}

void guard(const ui::Box& b, uint32_t elapsed, int bottomInset = 2) {
  if (!b.width || elapsed >= ui::kNewCardMs) return;
  const int inset = b.width <= 24 ? 4 : b.height >= 44 ? 18 : 12;
  const int length = (b.width - 2 * inset) * elapsed / ui::kNewCardMs;
  if (length > 0) canvas.fillRect(b.x + inset, b.y + b.height - 2 - bottomInset, length, 2, ds::kLabel3);
}
}  // namespace

void ui::countdownButton(const Box& b, const String& label, const Countdown& timer, uint32_t now) {
  const int cx = b.x + b.width / 2, cy = b.y + b.height / 2;
  const int width = ds::width(Type::Headline, label);
  if (b.height >= 64) {
    canvas.fillRoundRect(b.x, b.y, b.width, b.height, 16, ds::kGroup);
    ds::line(Type::Headline, ds::kOrange, label, cx, cy - 12, b.width - 12, baseline_center, ds::kGroup);
    undoRing(cx - 45, cy + 12, timer, now);
    ds::line(Type::Caption, ds::kOrange, "Tap to undo", cx - 24, cy + 12, 88, baseline_left, ds::kGroup);
  } else if (ringFits(b, label)) {
    canvas.fillRoundRect(b.x, b.y, b.width, b.height, b.height / 2, ds::kGroup);
    const int left = cx - (35 + width) / 2;
    undoRing(left + 13, cy, timer, now);
    ds::line(Type::Headline, ds::kOrange, label, left + 35, cy, width, baseline_left, ds::kGroup);
  } else ds::button(b, label, ds::kGroup, ds::kOrange);
}

bool ui::drawNotice(const Conversation& h, Notice reason) {
  namesMoving = false;
  if (!canvasReady) return false;
  canvas.fillSprite(ds::kBg);
  header(h);
  ds::line(Type::Title, ds::kOrange, "Not sent", 12, 72, 296);
  const bool selection = reason == Notice::Selection;
  ds::line(Type::Body, ds::kLabel, selection ? "Selection unavailable" : "Question closed", 12, 104, 296);
  ds::line(Type::Body, ds::kLabel, selection ? "Try again." : reason == Notice::Food ? "Nothing was sent." :
           "Answer on your Mac.", 12, 124, 296);
  pushFrame();
  M5.Display.waitDMA();
  return true;
}

// While Devin works on your food (minutes, from the DevinDash transcript): progress you can trust. What you asked for,
// Devin's latest real step, the time so far against the usual range, what has not happened yet (nothing ordered while
// it works), and Cancel always there. Placing or discarding: no Cancel, and no promise it cannot keep.
// Listing (Dec 9): your past orders are being fetched. Nothing can be ordered from it, so Close, never Cancel.
bool ui::drawFoodWorking(const Board& b, uint32_t now, const String& message, uint32_t elapsed) {
  const bool settling = elapsed < kNewCardMs;
  namesMoving = false;
  if (!canvasReady) return false;
  canvas.fillSprite(ds::kBg);
  foodHeader(14);
  const bool working = b.foodPhase == "working", placing = b.foodPhase == "placing", listing = b.foodPhase == "listing";
  if (!message.isEmpty()) {
    namesMoving |= ds::reveal(Type::Body, ds::kLabel, plain(message), 12, 62, 296, ds::kBg, 5);
  } else {
    ds::group(12, 28, 296, 40);
    namesMoving |= ds::reveal(Type::Headline, ds::kLabel, b.foodAsked.isEmpty() ? String("Food") : plain(b.foodAsked),
                              24, 48, 272, ds::kGroup);
    if (working || placing || listing) fetching(160, 96, now);
    else ds::status(RowState::Working, 160, 96, now / 250, 24, ds::kBg);
    const uint32_t seconds = b.foodElapsed + (now - b.foodAt) / 1000;
    const String clock = durationLabel(seconds);
    const char* status = working ? "Devin is working on it" : placing ? "Placing your order" :
                         listing ? "Getting your past orders" : "Removing the cart";
    const String step = plain(b.foodStep);
    const int x = std::max(12, 160 - ds::width(Type::Caption, step) / 2);
    const bool slow = working && seconds >= 300;
    if ((listing || slow) && !step.isEmpty())
      namesMoving |= ds::reveal(Type::Caption, ds::kLabel, step, x, 130, 308 - x);
    else centerLine(Type::Headline, status, 130, ds::kLabel);
    if (listing || slow) {
      centerLine(Type::Caption, clock + (listing ? " so far. Usually 1 to 2 minutes." : " so far. Longer than usual."), 150);
      centerLine(Type::Caption, listing ? "Nothing will be ordered." : "Nothing ordered yet.", 168);
    } else {
      namesMoving |= ds::reveal(Type::Caption, ds::kLabel2, step, x, 150, 308 - x);
      if (working) centerLine(Type::Caption, clock + " so far. Nothing ordered yet.", 168);
      else if (!placing) centerLine(Type::Caption, "Nothing will be ordered.", 168);
    }
  }
  if (!placing || !message.isEmpty()) {
    ds::control(kWorkCancel, Control::Secondary, working && message.isEmpty() ? "Cancel" : "Close", false, settling);
    if (settling) guard(kWorkCancel, elapsed);
  }
  pushFrame();
  M5.Display.waitDMA();
  return true;
}

namespace {
using ui::Box;
using ui::Choice;

Box action(int n, int slot, int y) {
  if (n == 1) return {12, y, 296, 44};
  if (n == 2) return {12 + slot * 152, y, 144, 44};
  return {12 + slot * 100, y, 96, 44};
}

// Dec 16: keep the original room test. A crowded question still offers its suggestion on the panel.
bool suggestionFits(const Choice& c, const String& question, int width) {
  if (c.instant || c.refused || ui::taskCard(c.id) || c.count > 4) return false;
  const bool body = question.length() > 80;
  const int top = c.count > 2 ? 58 : c.count && c.other ? 92 : 112;
  const auto lines = ds::wrap(body ? Type::Body : Type::Title, question, width, false, (top - 35) / (body ? 19 : 22));
  return lines.empty() || lines.back().next(question) == question.length();
}

String deadline(const Choice& c, uint32_t now, bool dense) {
  const uint32_t seconds = ui::answerSeconds(c, now);
  if (!ui::answerFits(c, c.count, now)) return dense ? "On your Mac" : "Answer on your Mac";
  const String time = seconds ? String(seconds) : String("<1");
  return (dense ? "In " : "Answer within ") + time + " s";
}

String pageHint(const Choice& c, int width) {
  String hint = String(c.page + 1) + "/" + String(ui::textPages) + "   Tap text for more";
  if (!c.seenAll) {
    for (int i = 0; i < c.count; ++i) {
      if (!approves(c, i)) continue;
      const String full = hint + "   " + plain(c.options[i]) + " on last page";
      hint = ds::width(Type::Caption, full) <= width ? full : hint + "   Choices on last page";
      break;
    }
  }
  return hint;
}

// Keep byte ranges for the whole readback, but only four display strings. Undo and guard frames reuse both.
struct DraftLayout {
  std::optional<uint32_t> revision;
  String text, hint;
  std::vector<ds::Line> lines;
  std::array<String, 4> visible;
  uint16_t page = 0;
  int count = 0;

  void update(Choice& c) {
    const bool fresh = revision != c.revision;
    if (fresh) {
      text = plain(c.question);
      lines = ds::wrap(Type::Body, text, 272, true);
      revision = c.revision;
    }
    ui::textPages = std::max(1, (int(lines.size()) + 3) / 4);
    c.page = std::min<int>(c.page, ui::textPages - 1);
    if (!fresh && c.page == page) return;
    page = c.page;
    count = std::min(4, int(lines.size()) - 4 * page);
    for (int i = 0; i < count; ++i) visible[i] = lines[4 * page + i].get(text);
    if (ui::textPages > 1) hint = String(page + 1) + " of " + String(ui::textPages) + "   Tap text for more";
  }
};

void draft(Choice& c, uint32_t now) {
  header(c.header, "Draft");
  c.reading = ui::kVoiceField;
  ds::group(c.reading.x, c.reading.y, c.reading.width, c.reading.height);
  static DraftLayout layout;
  layout.update(c);
  const int first = ui::textPages > 1 ? 72 : 102 - (layout.count - 1) * 10;
  for (int i = 0; i < layout.count; ++i)
    ds::line(Type::Body, ds::kLabel, layout.visible[i], 24, first + i * 20, 272, baseline_left, ds::kGroup);
  if (c.countdown.running()) undoHint(168, c.countdown, now, false);
  else if (ui::textPages > 1 && c.sent < 0)
    centerLine(Type::Caption, layout.hint, 168);
  // The chat and food services put Send at opposite indices. Never reorder the payload.
  for (int i = 0; i < c.count; ++i) c.buttons[i] = action(3, c.options[i] == "Delete" ? 0 : 2, 184);
  if (c.other) c.buttons[c.count] = action(3, 1, 184);
}

// The guard, deadline and undo tick without changing the words. A late suggestion can change the space
// above the actions even on the same card revision, so include its actual presence in the layout.
struct QuestionLayout {
  std::optional<uint32_t> revision;
  int width = 0;
  String text, hint;
  std::vector<ds::Line> lines;
  std::array<String, 4> visible;
  Type face = Type::Title;
  bool enoughRoom = false, shortArea = false, tight = false, seenAll = false;
  std::optional<uint16_t> page;
  int count = 0;

  void prepare(const Choice& c, int room) {
    if (revision == c.revision && room == width) return;
    revision = c.revision;
    width = room;
    text = plain(c.question);
    enoughRoom = suggestionFits(c, text, width);
    page.reset();
  }

  void update(Choice& c, bool small, int replyHeight) {
    if (!page || shortArea != small) {
      shortArea = small;
      face = ui::taskCard(c.id) || small ? Type::Body : Type::Title;
      lines = ds::wrap(face, text, width, true, face == Type::Title ? 3 : SIZE_MAX);
      if (face == Type::Title && !lines.empty() && lines.back().next(text) < text.length()) {
        face = Type::Body;
        lines = ds::wrap(face, text, width, true);
      }
      page.reset();
    }
    const bool packed = small && replyHeight && (lines.size() > 2 || replyHeight == 48);
    const int fit = small ? (packed ? 3 : 2) : 4;
    const bool paged = !c.instant && int(lines.size()) > fit;
    const int per = paged ? fit - 1 : fit;
    if (paged) ui::textPages = (int(lines.size()) + per - 1) / per;
    c.page = std::min<int>(c.page, ui::textPages - 1);
    if (page == c.page && tight == packed && seenAll == c.seenAll) return;
    tight = packed;
    page = c.page;
    seenAll = c.seenAll;
    count = std::min(per, int(lines.size()) - c.page * per);
    for (int i = 0; i < count; ++i) visible[i] = lines[c.page * per + i].get(text);
    if (paged) hint = pageHint(c, width);
  }
};

void decision(Choice& c, uint32_t now, bool offer) {
  const bool task = ui::taskCard(c.id);
  const bool counting = c.countdown.running(), guarded = c.settling(now);
  const bool available = !counting && c.sent < 0;
  constexpr int room = 296;
  static QuestionLayout layout;
  static Suggestion reply;
  static const String empty;
  const String& value = ui::previewingSuggestion() ? forcedSuggestion : c.suggestion;
  layout.prepare(c, room);
  reply.update(offer && layout.enoughRoom ? value : empty, room);
  const int actions = c.count + int(c.other);
  const bool stacked = !reply.height && c.count == 3 && !c.other &&
      std::any_of(c.options.begin(), c.options.begin() + 3, [](const String& s) { return ds::width(Type::Headline, s) > 132; });
  const bool grid = actions >= 4 || (actions == 3 && !c.other);
  const bool shortArea = stacked || actions > 4 || (reply.height && (grid || (c.other && c.count)));
  layout.update(c, shortArea, reply.height);
  const bool tight = layout.tight, paged = ui::textPages > 1;
  c.reading = {12, 44, room, shortArea ? (tight ? 56 : 44) : 80};
  const int step = tight ? 19 : layout.face == Type::Title ? 24 : 20;
  const int first = paged ? 54 : (tight ? 72 : shortArea ? 66 : 84) - (layout.count - 1) * step / 2;
  for (int i = 0; i < layout.count; ++i)
    ds::line(layout.face, ds::kLabel, layout.visible[i], 12, first + step * i, room);
  if (paged && available) ds::line(Type::Caption, ds::kLabel2, layout.hint, 12, shortArea ? 77 : 114, room);

  const int upper = tight ? 148 : shortArea ? 136 : 132;
  const int lower = tight ? 192 : 184;
  if (reply.height) {
    const int bottom = tight ? 148 : shortArea ? 132 : 176;
    c.suggestionBox = {12, tight ? 100 : bottom - reply.height, 296, tight ? 48 : reply.height};
    Box paint = c.suggestionBox;
    if (tight && reply.height == 44) paint.y += 2, paint.height -= 4;
    reply.draw(paint, c.countdown, !available || guarded || !ui::answerFits(c, ui::kSuggestion, now),
               c.pressed == ui::kSuggestion, c.sent == ui::kSuggestion);
    if (guarded) {
      // A three-line quote uses the full height. Put its guard under the arrow.
      if (reply.height == 48) paint.width = 24;
      guard(paint, c.visibleMs(now));
    }
  }
  const bool fullVoice = c.other && !grid;
  const bool lowerFree = !reply.height && !grid && !stacked && !c.other;
  const bool hintBelow = lowerFree || (fullVoice && c.count);
  for (int i = 0; i < actions; ++i) {
    if (paged && !c.seenAll && approves(c, i)) continue;
    if (stacked) c.buttons[i] = action(1, 0, 88 + 48 * i);
    else if (actions > 4) c.buttons[i] = action(std::min(2, actions - 2 * (i / 2)), i % 2, 88 + 48 * (i / 2));
    else if (grid) c.buttons[i] = action(std::min(2, actions - 2 * (i / 2)), i % 2, i < 2 ? upper : lower);
    else if (i == c.count) c.buttons[i] = action(1, 0, c.count || reply.height ? lower : upper);
    else c.buttons[i] = action(c.count, i, reply.height && !shortArea ? lower : upper);
  }

  const bool denseTime = c.timed && !lowerFree && available;
  const uint32_t timeColor = ui::answerSeconds(c, now) <= 10 ? ds::kOrange : ds::kLabel2;
  String tag = task && c.title.startsWith("New task - ") ? "New task" : "";
  if (denseTime) tag = deadline(c, now, true);
  header(c.header, tag, denseTime ? timeColor : ds::kLabel2, nullptr, ui::canLater(c) && available, guarded);
  if (guarded && ui::canLater(c)) guard({236, 6, 72, 32}, c.visibleMs(now));
  if (counting) {
    const int i = c.countdown.index;
    const bool ring = i == ui::kSuggestion || (i < c.count && !ringFits(c.buttons[i], plain(c.options[i])));
    if (hintBelow) {
      undoHint(lower + 22, c.countdown, now, ring);
      if (fullVoice) c.buttons[c.count] = {};
    } else {
      if (ring) undoRing(308 - ds::width(Type::Caption, "Tap to undo") - 20, 13, c.countdown, now, ds::kBg);
      ds::line(Type::Caption, ds::kLabel2, "Tap to undo", 308, 12, 76, baseline_right);
    }
  } else if (available && lowerFree) {
    if (c.timed) centerLine(Type::Subhead, deadline(c, now, false), 206, timeColor);
    else centerLine(Type::Caption, "Tap an answer", 206);
  } else if (available && c.count == 0 && !reply.height && !net::remoteConnected()) {
    centerLine(Type::Caption, "Tap Reply for instructions", 204);
  }
}

void noticeCard(Choice& c) {
  if (c.header.agent == "DevinDash") {
    foodHeader(14);
    ds::line(Type::Headline, ds::kLabel, c.header.title, 12, 34, 296);
  } else header(c.header);
  const String question = plain(c.question);
  const bool timeout = question.startsWith("Time ran out.");
  if (timeout) {
    ds::line(Type::Title, ds::kOrange, "Time ran out", 12, 72, 296);
    details(question.substring(14), Type::Body, 104, 20, 4);
  } else refusal(question);
  c.buttons[0] = action(1, 0, 184);
}

Box actionFill(const Box& b) {
  if (b.y == 148 || b.y == 192) return {b.x, b.y + 2, b.width, b.height - 4};
  return b;
}

void choices(Choice& c, uint32_t now, bool talking) {
  const bool guarded = c.settling(now);
  const bool locked = guarded || c.countdown.running() || c.sent >= 0;
  for (int i = 0; i < c.count; ++i) {
    const Box b = actionFill(c.buttons[i]);
    if (!b.width) continue;
    const String label = plain(c.options[i]);
    if (c.countdown.index == i) {
      ui::countdownButton(b, label, c.countdown, now);
      continue;
    }
    const bool pressed = c.pressed == i;
    const bool primary = (c.compact && label == "Send") || (ui::taskCard(c.id) && label == "Start");
    const bool yesNo = label == "Yes" || label == "No";
    const Control style = primary ? Control::Primary : c.compact && label == "Delete" ? Control::Destructive
                        : label == "Yes" && c.other ? Control::Yes : Control::Secondary;
    const Type type = yesNo || (ui::taskCard(c.id) && label == "Cancel") ? Type::Title : Type::Headline;
    if (c.sent == i && !c.instant) {
      ds::button(b, c.compact && label == "Delete" ? "Deleting..." : "Sending...", ds::kGroup, ds::kLabel);
    } else {
      namesMoving |= ds::control(b, style, label, pressed, locked || !ui::answerFits(c, i, now), false, type);
    }
    if (guarded) guard(b, c.visibleMs(now));
  }
  const Box b = actionFill(c.buttons[c.count]);
  if (c.other && b.width) {
    const bool reply = c.otherLabel == "Reply" || !c.count;
    static const String other = "Hold to say something else";
    if (c.otherLabel == "Redo") talkButton(b, c.otherLabel, talking, locked, reply);
    else if (reply) talkButton(b, "Hold to reply", talking, locked, true);
    else if (b.width < 200) talkButton(b, "Hold to talk", talking, locked);
    else if (c.otherLabel.isEmpty() || c.otherLabel == "Other") talkButton(b, other, talking, locked);
    else talkButton(b, plain(c.otherLabel), talking, locked);
    if (guarded) guard(b, c.visibleMs(now));
  }
}
}  // namespace

bool ui::suggestionCurrent(const Choice& card, const Board& board) {
  // Only the card supplies the wait. A row that moved on or disappeared invalidates it.
  if (!board.show) return true;
  for (int i = 0; i < board.rowCount; ++i) {
    if (board.rows[i].key == card.key && board.rows[i].wait == card.wait) return true;
  }
  return false;
}

bool ui::drawChoice(Choice& c, uint32_t now, const Board* board, bool talking) {
  namesMoving = false;
  textPages = 1;
  if (!canvasReady) return false;
  canvas.fillSprite(ds::kBg);
  const bool counting = c.countdown.running(), settling = c.settling(now);
  // Dec 16: a late suggestion must not move an answer under a finger or during undo.
  const bool fixed = c.pressed >= 0 || counting || c.sent >= 0 || talking;
  const bool offer = fixed ? c.suggestionBox.width > 0 : previewingSuggestion() || !board || suggestionCurrent(c, *board);
  c.suggestionBox = c.reading = {};
  c.buttons = {};
  if (!c.dismissable && !c.reorder && !c.food) {
    if (c.compact) draft(c, now);
    else if (c.refused && c.count == 1) noticeCard(c);
    else decision(c, now, offer);
    choices(c, now, talking);
    pushFrame();
    M5.Display.waitDMA();
    return true;
  }
  if (c.dismissable) {
    controlCenter(c, now);
    pushFrame();
    M5.Display.waitDMA();
    return true;
  }
  foodHeader(10);
  if (c.pendingRow >= 0 || (counting && pastOrderRow(c, c.countdown.index))) {
    methodSwitch(c.method);
  } else if (c.loading) {
    const String clock = durationLabel(c.visibleMs(now) / 1000);
    const int w = ds::width(Type::Subhead, clock);
    ds::spinner(20, 42, 7, now / 250, ds::kWater);
    ds::line(Type::Subhead, ds::kLabel, "Checking for newer orders", 40, 42, 260 - w);
    ds::line(Type::Subhead, ds::kLabel2, clock, 308, 42, w, baseline_right);
  } else if (counting) {
    centerLine(Type::Subhead, "Tap anywhere to undo", 38);
  } else {
    namesMoving |= ds::reveal(Type::Headline, ds::kLabel, plain(c.question), 12, c.reorder ? 42 : 38, 296);
  }
  for (int i = 0; i < c.count; ++i) {
    const auto b = choiceButton(c, i);
    if (!b.width) continue;
    const bool dim = (counting && c.countdown.index != i) || (c.sent >= 0 && c.sent != i) || settling ||
                     !answerFits(c, i, now) || (c.pendingRow >= 0 && c.pendingRow != i) || (c.loading && pastOrderRow(c, i));
    if (pastOrderRow(c, i)) pastOrder(c, i, b, dim, now);
    else if (c.reorder) {
      if (c.pressed == i) ds::group(b.x, b.y, b.width, b.height);
      ds::line(Type::Subhead, dim ? ds::kLabel3 : ds::kLabel, c.sent == i ? "Closing..." : "Not now",
               160, 216, 272, baseline_center, c.pressed == i ? ds::kGroup : ds::kBg);
    } else pricedItem(c, i, b, dim, now);
    // Dec 16: two clear pixels below the lowest descender, including in the three-order layout.
    if (settling) guard(b, c.visibleMs(now), pastOrderRow(c, i) ? 1 : 2);
  }
  if (c.other) {
    const auto b = choiceButton(c, c.count);
    if (b.width) talkButton(b, "Hold to say something else", talking, counting || settling || c.sent >= 0);
    if (settling) guard(b, c.visibleMs(now));
  }
  if (c.reorder && !counting && c.pendingRow < 0 && orderCount(c) == c.count)
    centerLine(Type::Caption, "Hold to ask for another past order", 216);
  pushFrame();
  M5.Display.waitDMA();
  return true;
}

void ui::kit::present(bool sliding) {
  namesMoving = sliding;
  ::pushFrame();
  M5.Display.waitDMA();
}

void ui::kit::beaver(const Box& box, Mood mood, bool speaking, uint32_t frame, bool sky) {
  art = box;
  ::beaver(mood, speaking, frame, sky);
  art = kBeaver;
}

void ui::kit::usageBar(const Board& board, uint32_t now) { usageLine(board, 210, false, false, now); }

String ui::kit::plain(const String& text) { return ::plain(text); }
void ui::kit::fittedLine(const String& text, int x, int y, int width) { ::fittedLine(text, x, y, width); }

bool ui::animating() { return namesMoving; }

void ui::setOrdersTest(bool test) { ordersTest = test; }
void ui::setCacheWarn(uint32_t seconds) { cacheWarnSeconds = seconds ? seconds : 600; }
