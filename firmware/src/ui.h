#pragma once

#include <Arduino.h>
#include <array>
#include <optional>

enum class Mood {
  Asleep,
  Idle,
  Listening,
  Thinking,
  Speaking,
  Confirm,
  Ordered,
  Tracking,
  Error,
  NoBackend,
  Resting,
  Busy,
  Perked,
  Hungry,
  Panic,
  Fainted,
  Chomp,
  BellyPat,
};

namespace ui {
constexpr uint32_t kConfirmMs = 1500;

struct Cart {
  uint32_t revision = 0;
  int32_t itemCount = 0;
  String store;
  std::array<String, 4> items;
  String total;
  String eta;
  String address;  // the saved delivery address label ("Home"), when DevinDash named it (lab launcher)
  // Reorder only (Dec 3): set by the lab launcher only on a cart it checked against the past order you picked.
  // In DevinDash a cart without it never shows an Order button.
  String reorderOf, reorderRef;           // the restaurant, and the past order's date or reference ("Nov 21")
  std::array<String, 4> reorderItems;     // every item with its customizations ("1x Chicken salad (no cheese)")
  // How the checked cart comes (Dec 9): "pickup" or "delivery", empty when the lab named none. Pickup names its place
  // (the store's street); delivery names its saved address label in `address`.
  String fulfillment, pickupFrom;
  uint32_t orderedAt = 0;  // Dec 16: local time of this Ordered event, independent of the confirmation window
  int32_t orderedClock = -1;
};

// A checked reorder that names its method and the place that method needs: the only cart that shows Order (Dec 9).
inline bool orderable(const Cart& c) {
  if (c.reorderOf.isEmpty()) return false;
  if (c.fulfillment == "pickup") return !c.pickupFrom.isEmpty();
  return c.fulfillment == "delivery" && !c.address.isEmpty();
}

struct Box {
  int x, y, width, height;

  bool contains(int px, int py) const {
    return px >= x && px < x + width && py >= y && py < y + height;
  }
};

// Lab layout: a smaller beaver in the corner, the headline beside it, the session rows below.
constexpr Box kBeaver{8, 8, 96, 72};
// Outside the cart, the whole screen is the talk button (the beaver alone is now too small a target).
constexpr Box kTalk{0, 0, 320, 240};
constexpr Box kHold{164, 156, 144, 64};   // Order: hold for kConfirmMs to start the undo timer
constexpr Box kCancel{12, 156, 144, 64};  // Cancel beside Order, immediate
constexpr Box kWorkCancel{12, 184, 296, 44};  // Cancel when there is no Order button

// Session states as the lab sends them.
enum class RowState : uint8_t { Working, Waiting, Finished, Error };

struct BoardRow {
  String title;  // 2 to 4 words: what the agent is doing
  String where;  // second line: "repo / agent"
  String detail;  // what it needs or is doing, for the row's panel
  String key;     // the lab's session key ("claude:<id>"), to open it on the Mac
  String agent;   // "Claude Code", "Codex" or "Devin": its logo on the main list, so similar chat names tell apart
  String tag;
  RowState state = RowState::Working;
  uint32_t age = 0;  // seconds when the board arrived
  uint32_t cache = 0;  // seconds of Claude's prompt cache left when the board arrived; 0: none to watch (cache_watch.py)
  uint32_t wait = 0;  // which state of the row this is: Hide and Send both name the one you saw
  String suggestion;
};

// The usage monitor's colors: the lab decides (five-hour thresholds, weekly pace) and the beaver only paints.
enum class Tone : uint8_t { Normal, Good, Ahead, Over, Dim };

struct UsageItem {
  String label;  // "5h", "wk", "Fable", "month"
  uint8_t pct = 0;
  String value;  // an amount with no limit ("$3.54", Devin this month): shown instead of the percent, no meter
  Tone tone = Tone::Normal;
};

// One agent in the usage bar, drawn with its logo ("claude", "openai", "devin").
struct UsageGroup {
  String logo;
  std::array<UsageItem, 3> items;
  uint8_t count = 0;
  bool stale = false;
};

struct Fed {
  uint8_t lit = 0, of = 0;  // zero segments means the service sent no bar
  String step;
};

// The board's beaver is independent of the voice and cart moods (Dec 15). Idle means the old board.
struct Beaver {
  Mood mood = Mood::Idle;
  uint32_t chomp = 0;
  Fed fed;
  std::optional<uint32_t> fedBurst;  // an absent counter isn't a reading of zero
  int32_t dam = 0;
  String line;
  String lunch;  // the Lunch row's words ("Lunch? Demo Taqueria"), empty: no row (Dec 15)
  String bagEta;  // empty when no order is on its way
};
Mood beaverMood(const char* name);
void updateBeaver(const Beaver& before, const Beaver& after);
#ifdef BEAVER_DEV_CONSOLE
void forceMood(Mood mood);
void forceDam(int32_t logs);
void forceFed(int lit);
void fedBurst();
void forceLunch(const String& label);
void forceBag(const String& eta);
void forceSuggestion(const String& text);
bool previewPending();
#endif
bool validSuggestion(const char* text, size_t length);
const String& rowSuggestion(const BoardRow& row, int index);
bool previewingSuggestion();
void chomp();
bool hasBeaver(const Beaver& beaver);
bool beaverFrameDue(uint32_t now, uint32_t lastFrame, bool normalDue);
enum class FaceTarget : uint8_t { None, List, Lunch, Bag };
FaceTarget faceTarget(int x, int y);
Box menuButton();
void showList();
void showFace();
void listActivity(uint32_t now);

// The lab's "board" message: only the lab firmware asks for it (hello with "board": true).
struct Board {
  Beaver beaver;
  bool focus = false;
  bool muted = false;
  bool talkMode = false;
  bool chimeMode = false;
  std::array<UsageGroup, 3> usage;
  uint8_t usageCount = 0;
  bool show = false;
  String headline;
  String today;  // "Today: 3h 12m of agent work, up to 3 at once"
  std::array<BoardRow, 5> rows;
  uint8_t rowCount = 0;
  String footer;
  bool card = false;
  uint32_t cardId = 0;
  String cardAgent, cardTitle, cardStatus;
  RowState cardState = RowState::Finished;
  bool cardHeld = false;
  bool cardVisible() const { return card && !cardHeld; }
  uint32_t receivedAt = 0;
  // DevinDash has the screen (the lab's "food" frames): the working screen's facts. A board with show=true clears them.
  bool food = false;
  // phase: working (Cancel, "nothing ordered yet"), placing, discarding, listing (your past orders: Close, Dec 9)
  String foodAsked, foodStep, foodPhase;
  uint32_t foodElapsed = 0, foodAt = 0;   // seconds Devin had worked when foodAt (millis) arrived
  // The agents a new task may go to (the lab's "tasks": "claude", "codex", "antigravity", "devin"). None: voice tasks
  // are off, and the main screen has no New task button.
  std::array<String, 4> tasks;
  uint8_t taskCount = 0;
};
void pollFedSound(const Board& board);
// The belly pat is playing on the beaver's own screen: cards wait until it is done (Sahar, Dec 16).
bool fedCelebrating(uint32_t now);

// The undo timer every button that acts uses: a touch starts it, the button's fill drains over `durationMs`, a second
// touch undoes it, and only when it runs out does the action happen. One component, so every button feels the same.
constexpr uint32_t kHighRiskMs = 3000;  // was 5 s for every button (Dec 4: 3 s, and none when nothing leaves)
struct Countdown {
  int8_t index = -1;  // which button is counting (-1: none)
  uint32_t startedAt = 0;
  uint32_t durationMs = kHighRiskMs;

  bool running() const { return index >= 0; }
  // Two kinds of action (Dec 4): what reaches an agent or orders (Send, Yes, No, an option, a past order,
  // Order) counts down kHighRiskMs with undo; what stays here (Open on Mac, Hide, Delete, Cancel, Not now, OK) acts at
  // once (0 ms: done on the next frame, through the same path).
  void start(int8_t button, uint32_t now, uint32_t ms = kHighRiskMs) { index = button; startedAt = now; durationMs = ms; }
  void cancel() { index = -1; }
  bool due(uint32_t now) const { return running() && now - startedAt >= durationMs; }
  // What is left, from 1 (just touched) to 0 (acting now).
  float left(uint32_t now) const {
    if (!running()) return 0.0f;
    const uint32_t gone = now - startedAt;
    return gone >= durationMs ? 0.0f : 1.0f - static_cast<float>(gone) / durationMs;
  }
};
// Where row i was painted on the main board. A touch there opens its panel.
Box rowBox(int i);
Box suggestionEnd(const Box& row);  // Dec 16: the right end of this row, including paired chats
constexpr int8_t kSuggestion = 7;  // separate from the six options, Other (count) and the four panel buttons
constexpr Box kVoiceField{12, 48, 296, 108};
struct Conversation {
  String agent, title;
  bool reserveLater = false, large = false;
};
Conversation conversation(const BoardRow& row);
enum class VoicePhase { Ready, Listening, Writing };
bool drawVoice(const Conversation& header, VoicePhase phase, uint32_t now, bool review, bool replacing = false,
               bool example = false, bool live = false);
void feedback(const String& message, bool live = false);
// Working rows omit Hide. The other utilities share the same row.
Box panelButton(int i, bool hideable);  // 0 = Hold to reply, 1 = Open on Mac, 2 = Hide (empty when !hideable), 3 = Close
// New task (Dec 5 design). The main screen's header button never records: a tap, or a
// hold, opens the New task screen. That screen: one talk button per agent the lab lists (hold: record a task for it; a quick tap: the talk
// screen) and Close. `pressed`: the agent button under the finger (-1: none).
Box newTaskButton();
Box taskAgentButton(int i, int count);
Box taskCloseButton();
bool drawNewTask(const Board& board, int8_t pressed);
// "Claude Code", "Codex" or "Devin" for the lab's agent id.
String taskAgentName(const String& agent);
// The New task confirmation is the lab's task card ("task:" ids): Start counts down, Cancel acts at once.
inline bool taskCard(const String& id) { return id.startsWith("task:"); }
bool drawRowPanel(const BoardRow& row, const String& suggestion, uint32_t receivedAt, int8_t pressed, uint32_t now,
                  const Countdown& timer, Box& suggestionBox, const Conversation* writing = nullptr);
// The cart's undo timer (Order or Cancel touched), drawn on the cart screen; nullptr when none runs.
void setCartCountdown(const Countdown* timer);
// Dec 16: the same replay check as touch, including a failed or interrupted reading.
enum class OrderState { Reading, Replay, Sending, Cancelling };
void setOrderState(OrderState state);

// Keep the verb beside the ring throughout undo.
void countdownButton(const Box& box, const String& label, const Countdown& timer, uint32_t now);

constexpr uint32_t kNewCardMs = 1200;  // a new question ignores touches this long, so a tap meant for the last one misses

// A decision an agent waits on (its question and up to four options), drawn over everything else. You touch an option.
struct Choice {
  bool active = false;
  uint32_t revision = 0;
  String id, agent, title, question;
  Conversation header;
  String parentId;  // Dec 16: the question this draft actually covered
  std::array<Box, 7> buttons{};  // wire indices, including Other
  Box reading{};
  bool failed = false;
  String key;  // an agent's question: its chat's row on the board ("claude:<id>"), where Later's tap brings it back
  uint32_t wait = 0;  // always the card's own wait, even if the board has moved on
  String suggestion;
  Box suggestionBox{};  // where the last frame actually had room for it
  std::array<String, 6> options;  // the control center has six tiles
  uint8_t count = 0;
  int8_t pressed = -1;  // the option under your finger
  int8_t sent = -1;     // the option you chose, until the lab closes the card
  uint32_t answeringAt = 0;  // the existing eight-second wait while writing
  std::optional<uint32_t> shownAt;  // first frame on screen, independent of the Mac's deadline
  bool other = false;   // the last button is "Other - hold to speak" (your own words, like Claude's Other)
  String otherLabel;    // that button's label ("Other", or "Redo" on a prompt draft)
  bool compact = false; // the text needs the room (a prompt draft): one row of buttons at the bottom
  bool instant = false; // a menu acts at once
  bool dismissable = false;  // the control center: a touch outside the buttons closes it
  bool redo = false;    // Redo / Other counted down: "hold anywhere and say it", a tap goes back to the card
  bool food = false;    // DevinDash's options ("style": "food"): one row per option, its name and its price
  bool reorder = false; // past orders to reorder ("style": "reorder"): restaurant, items, price, last time per row
  std::array<String, 4> prices;   // each option's price ("$4.50"), empty when DevinDash gave none
  std::array<String, 4> details;  // reorder: each past order's items with their customizations
  std::array<String, 4> dates;    // reorder: when each was last ordered ("Nov 21"), empty when unknown
  std::array<String, 4> methods;  // reorder: how each came ("pickup", "delivery"), empty when DoorDash's record is unknown
  // Reorder, Dec 9: DoorDash is being asked for newer orders; these rows are the saved ones, dim and untouchable.
  bool loading = false;
  String method;          // reorder: the method the touched row goes with; the switch above the rows changes it
  int8_t pendingRow = -1; // reorder: the row touched whose method is unknown: nothing counts until Pickup or Delivery
  Countdown countdown;  // the option you touched, before it is sent
  uint16_t page = 0;      // a spoken draft longer than the box: which four lines are shown (a tap on the text: the next)
  bool seenAll = false;  // its last lines have been on screen: only then may a decision approve
  bool refused = false;  // a DevinDash refusal or notice ("style": "refused"): OK or Cancel only
  // A permission request's deadline on the Mac ("left_ms", Dec 4): then its own dialog takes over. When it passes
  // (millis); paging never moves it, and the same card sent again brings what is left then.
  bool timed = false;
  uint32_t endsAt = 0;

  // The touch guard of a card that just took the screen (Dec 3): its first kNewCardMs ignore touches, and its buttons
  // are drawn dim meanwhile so the wait shows (Dec 4).
  uint32_t visibleMs(uint32_t now) const { return shownAt ? now - *shownAt : 0; }
  bool settling(uint32_t now) const { return visibleMs(now) < kNewCardMs && !dismissable && !instant; }
};
// A card option that leaves nothing behind: no undo time. Known by the card, never by the word alone (Codex, Dec 4:
// an agent's own option named "OK" must keep its 3 s): Delete on your draft, Not now on past orders, OK or Cancel on
// a DevinDash refusal.
inline bool lowRisk(const Choice& c, const String& label) {
  return (c.compact && label == "Delete") || (c.reorder && label == "Not now") ||
         (c.refused && (label == "OK" || label == "Cancel")) || (taskCard(c.id) && label == "Cancel");
}
// A past order's row on the reorder card (every option but "Not now"): the touch that picks it names a method.
inline bool pastOrderRow(const Choice& c, int i) {
  return c.reorder && i >= 0 && i < c.count && c.options[i] != "Not now";
}
// The Pickup (0) / Delivery (1) switch above the past orders, shown while a row waits for its method or counts down.
Box methodSegment(int i);
extern const char* const kMethods[2];  // "pickup", "delivery": the wire's words, in the switch's order
// A card with a deadline: an option starts only if its undo time ends before it, less a margin for the trip to the
// Mac (Dec 4: an answer still counting down when the request ran out was lost). answerSeconds: how long is left to
// touch an option that counts down; 0 when too late here.
constexpr uint32_t kAnswerMarginMs = 1000;
inline bool answerFits(const Choice& c, int i, uint32_t now) {
  const uint32_t undo = i < c.count && lowRisk(c, c.options[i]) ? 0 : kHighRiskMs;
  return !c.timed || static_cast<int32_t>(c.endsAt - now) >= static_cast<int32_t>(undo + kAnswerMarginMs);
}
inline uint32_t answerSeconds(const Choice& c, uint32_t now) {
  const int32_t ms = static_cast<int32_t>(c.endsAt - now) - static_cast<int32_t>(kHighRiskMs + kAnswerMarginMs);
  return ms > 0 ? (static_cast<uint32_t>(ms) + 999) / 1000 : 0;
}
// Later (Dec 5 review): an agent's question (yes/no, open, a permission) can be put aside to look at the list. On this
// beaver only: nothing is sent, the lab still waits, a deadline keeps running, and a tap on its chat's row brings it
// back. Only a card the lab tied to a row ("key"): never a draft, the control center, DevinDash or a notice.
inline bool canLater(const Choice& c) {
  return !c.key.isEmpty() && !c.compact && !c.dismissable && !c.instant && !c.food && !c.reorder && !c.refused;
}
Box laterButton();  // its touch area: the right end of the card's top line, where a small "Later" chip sits
// The reorder cart's items did not all fit on the screen: Order stays off (Codex, Dec 4).
extern bool cartCut;
// A new board can arrive between painting a status card and tapping it (Sol, Dec 16).
extern std::optional<uint32_t> shownCardId;
// Hit the exact slot that was painted for this wire index.
Box choiceButton(const Choice& choice, int i);
// Dec 16: Send is available on every draft page. A decision must be read through before approval.
Box pageTextBox(const Choice& c);
extern int textPages;
bool suggestionCurrent(const Choice& card, const Board& board);
Conversation conversation(const Choice& card);
enum class Notice { Question, Food, Selection };
bool drawNotice(const Conversation& header, Notice reason);
// While Devin works on your food: what you asked for, Devin's latest step, the minutes so far, and Cancel (working).
// `message`: what DevinDash said when it is not working (a question with no buttons, "I lost Devin for a moment"):
// shown with Close instead of the spinner, so no DevinDash screen is left without a way out (Dec 4).
// `elapsed`: time since the screen came up (main.cpp's touch guard): its button is dim and does nothing yet.
bool drawFoodWorking(const Board& board, uint32_t now, const String& message, uint32_t elapsed);
bool animating();
#ifdef BEAVER_DEV_CONSOLE
// Demo mode (the console's "demo on", until a restart): the lab may send taps over Wi-Fi ("demo_tap") to drive a
// filmed demo, and every scripted tap shows a ring where it lands, like a phone's screen recording shows touches.
extern bool demo;
void markTap(int x, int y);
bool tapMarkShown(uint32_t now);  // a ring is on screen now: frames keep coming until it fades
#else
constexpr bool tapMarkShown(uint32_t) { return false; }
#endif
void setCacheWarn(uint32_t seconds);  // times turn orange with this much prompt cache left (the board's cache_warn)
void setOrdersTest(bool test);  // food orders are a dry run: the cart says "Test, no charge" before you touch Order
bool drawChoice(Choice& choice, uint32_t now, const Board* board = nullptr, bool talking = false);

void begin();
void activity(uint32_t now);
void pollPower(uint32_t now);
// The idle carousel's Night view: the backlight stays dim until it wakes (activity alone does not undo it).
void setNight(bool on);
// Page dots on the main board: `count` pages with `current` filled (0 = the board). count < 2 hides them.
void setPageDots(uint8_t count, uint8_t current);
// Local time for the status bar (seconds since midnight, -1 hides it).
void setClock(int32_t secondsOfDay);
// Dec 16: feedback only, the key captured on touch down still owns the gesture.
void setBoardPress(int row, bool newTask);
// `liveText` is true when `caption` is speech, a transcript or a status line rather than the ambient caption.
bool draw(Mood mood, const String& caption, const Cart& cart, bool dryRun,
          bool canConfirm, uint32_t holdMs, const Board& board, bool liveText, bool macAsleep = false);
#ifdef BEAVER_DEV_CONSOLE
// The console's "shot": the last frame over USB serial (scripts/screen_shot.py turns it into a PNG).
void shot();
#endif
}
