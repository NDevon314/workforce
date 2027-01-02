# What's new

## 0.2.52 - 2027-01-02

- More engineers work beside a long video. Each counts for the memory it really uses on average, 0.5 GB until ten have been
  measured, and no longer for its highest moment.
- Fair turns: when engineers have waited five minutes for memory, the next job or picture on the graphics card lets up to three
  of them start first, and waits three minutes at most. A card job that waits for memory gets the room that comes free before
  new engineers do, for 20 minutes at a time.
- A job on the graphics card counts with the memory ComfyUI takes for it, and the same job needs no room next time for what is
  still loaded.
- When Windows made its page file bigger, that no longer counts as room for more work. So it doesn't grow step by step.
- A long job on the card that can't fit beside your own programs still gets a turn: after ten minutes, or after half an hour if
  it would fit once engineers are done. Windows may make its page file bigger for it.
- Engineers leave room for the moments when their own commands take more.

## 0.2.51 - 2027-01-02

- When engineers wait for memory, an idle ComfyUI or local model that holds it is asked to unload. Only after five minutes
  without use, at most every half hour, and only when an engineer can start because of it, since loading it again takes time.
- A job waiting for the graphics card no longer makes ComfyUI unload more than once in ten minutes.

## 0.2.50 - 2027-01-02

- GPT use now lasts the whole week of your ChatGPT plan. It may use 5% at once and about 13% more each day, up to 95% at the
  reset. Above that line it's eased off: Claude does the new work of GPT staff, and leaders no longer have to say why they
  use Claude.
- While Claude is at its limit too, GPT does a few tasks at a time: 8 just above the line, down to 2 further up. Requests that
  stood still longest go first. The rest waits in line for Claude's reset. Staff cards say so, and it isn't a failure.
- What you write is always answered at once, and a task you give someone yourself never waits for this.
- When OpenAI resets the week early, GPT use goes up again by itself and the feed says so. Two readings have to agree first.
- The ChatGPT meter shows what is used, what would be fine by now, and "eased off".
- Nothing changes if only GPT is connected, if GPT is your primary provider, or for a GPT model you picked for someone.
  `codex.pace: false` in config.yaml turns it off.

## 0.2.49 - 2027-01-02

- Work starts only when there is room for it in memory, so Windows no longer has to make its page file bigger for your staff.
  Workforce counts what it let in but hasn't filled its memory yet, so ten starts in one second don't all pass.
- 3 GB always stays free for your own programs, and on Windows also the last tenth of what it can promise: below that it
  makes the page file bigger.
- Big jobs wait for room too: commands on the graphics card, and programs that Claude engineers announce as big. A job
  that waits leaves the card to others. One larger than the computer is told so at once.
- Pictures go on when ComfyUI already has its model loaded.
- While memory is short, an idle ComfyUI is asked to let its model go. Nothing that runs is ended to make room.
- Staff who wait say so on their cards, and the Compute line shows how many wait. Waiting isn't a failure.
- On Windows, engineers see again what their commands on the graphics card print.

## 0.2.48 - 2027-01-01

- The newest open question puts its business first in the Inbox and All businesses.
- You can skip eligible questions in Inbox and Questions for you right away. Each card explains what will happen before you confirm.

## 0.2.47 - 2027-01-01

- The "Brain gap: 3 quick facts" question is gone, also where it was still open. What you answered before stays.
- Shared facts fill by themselves. The team can save a short request or answer you wrote, word for word, without asking. If you never said what
  the business makes or who it's for, it writes down its best guess, marked as the team's assumption. What you say wins over
  it, and you can edit or delete it under More → Shared facts.
- Anything else the team suggests still waits for your approval.

## 0.2.46 - 2027-01-01

- Ultra on Automatic uses more of each Claude 5-hour session. A short busy spell no longer makes it rest while little is
  used: it may use 20% at once and 15% more each hour, up to 95% at the reset. It used to stop at 90%.
- It switches between on and resting less often.
- The weekly limit still comes first: Ultra rests when the week is used too early. At the start of a week there is room for
  about one full session.

## 0.2.45 - 2027-01-01

- Once a day, scratch folders of tasks that ended more than three days ago are deleted for good (`.cache/<task id>`). A folder
  stays when something in it changed since, when it has a link in it, or when open work, a chat, a note or the Gallery mentions it.
  `scratch_cleanup: false` in config.yaml turns it off.

## 0.2.44 - 2027-01-01

- The free disk space shown is that of the drive your businesses are saved on, not of the drive Workforce is on.
- You're told when less than 40 GB is left there, at most every six hours.

## 0.2.43 - 2027-01-01

- GPT staff are asked again in more cases when they give up a task because they "have no tools", though they do. Of 131 failed
  tasks, 18 ended that way, and 7 of those weren't noticed before.

## 0.2.42 - 2027-01-01

- Staff get the lessons that fit their task. Everyday words such as "before" and "file" no longer decide which ones they
  see, and the lessons someone learned themselves count for more.
- Lessons and facts match words in any alphabet.

## 0.2.41 - 2027-01-01

- What you're typing is saved while you type. After a restart, an update or a closed window it's back in its box: answers and
  picks in the Inbox, messages, requests, comments, forms, and files you were editing.

## 0.2.40 - 2027-01-01

- You can talk to the manager in All businesses: ask how things stand, or say what you want done and press the button it
  gives you. Nothing happens without that click. It also answers while its automatic reviews are off.

## 0.2.39 - 2027-01-01

- All businesses can show only the ones that need you, are stuck or are paused, and opens a business's staff or what's stuck.

## 0.2.38 - 2027-01-01

- A full file path in a question, such as W:\...\clip.mp4, is a link when the file is in that business's folder. Staff name
  files by their path, so there's a link to click.
- The manager leaves Ultra on Automatic alone: it rests by itself when Claude runs low and comes back.

## 0.2.37 - 2027-01-01

- Businesses that wait for you come first in All businesses, and each count opens those questions.
- Phones have four tabs in the Simple view: Inbox, Tasks, Messages and More.
- In a question the suggested answer stands out, and Explain this is under Show details.
- Simple and Advanced are in Settings, and Notify me is in the bell.
- The manager over all businesses sees which big tasks are finished.

## 0.2.36 - 2027-01-01

- While your Claude plan is fuller than your ChatGPT plan, leaders give new code and script tests to GPT engineers. They can
  still use a Claude engineer by saying why, such as a download or a look at pictures, and the reason is in their log.

## 0.2.35 - 2027-01-01

- All businesses, at the top of the page, shows every business at once: what it does, what waits for you, its tokens today and
  Ultra, with the buttons for all of them. Staff activity and Tokens today open from there.
- A manager over all your businesses, off until you turn it on. It reads a short summary of each business and reports what
  matters across them, with at most three suggestions. By itself it only turns Ultra off when the Claude limit runs low and
  stops a repeated task nobody has started, and it says so each time.
- Pictures and sketches on the options of a question open large: click the picture, or Enlarge. That never chooses the option.
- The graphics card's status says when a picture job may come from a staff script, not only "outside Workforce".

## 0.2.34 - 2027-01-01

- Staff now get the decisions and facts from your Brain that fit the task they're on. Before, only the newest few reached
  them, so older ones, such as a name or a look you chose, could be missed.

## 0.2.33 - 2027-01-01

- One button turns Ultra off in every business, in the Ultra window and in the business menu.
- Ultra on Automatic checks its pace 10 minutes after the Claude plan's 5-hour limit resets, not only after 30.

## 0.2.32 - 2027-01-01

- Businesses with similar work hear more of what the others found out. Staff get the findings about the same kind of job,
  not those that only share everyday words with their task, and at most two of the six come from their own business.

## 0.2.31 - 2026-12-29

- Pause all, at the top of the page, stops every business at once. Resume all starts them again, except the ones you had
  paused yourself.

## 0.2.30 - 2026-12-28

- Tokens today shows recorded steps, commands, file reads and output size. Repeats count the last 64 distinct commands or files.
- Leaders give out one outcome per task and run the full tests once for work that belongs together. Tasks with long test lists
  used more than twice the tokens.

## 0.2.29 - 2026-12-28

- Tokens today shows each business's share and its five largest tasks. Tracking starts when installed.
- GPT engineers use less context in standard mode. Ultra still lets them call on extra Codex helpers.

## 0.2.28 - 2026-12-28

- Fewer tokens for the same work. Claude workers' steps are saved for five minutes instead of an hour, which is cheaper to
  write: a test step cost 28% less.
- Leaders read reports that arrive soon after a turn together, instead of one turn for each. Your messages, questions and
  problems still get an answer at once. `limits.leader_gather_s` sets how long (90 seconds, 0 = off).
- Staff check each other's work once, for several changes together, and never check a check. Engineers are told to use
  fewer steps and shorter output.

## 0.2.27 - 2026-12-28

- Staff pages describe what each person is doing in everyday language.
- Finished work shows the four latest tasks first. Expand earlier tasks and file lists when you need them.

## 0.2.26 - 2026-12-28

- The Inbox puts businesses with open questions and nobody working first, unless you paused them.
- Setup and hiring explain which tools GPT engineers can use through Workforce.

## 0.2.25 - 2026-12-28

- Click anyone on staff to see what they're doing now, their last steps, what's next and what they finished today, with
  links to the files. Model, history and management buttons are folded away below.
- GPT engineers can now make pictures, run any ComfyUI job, use local models and read web pages. Workforce does that part
  for them, in the same queue and with the same approvals, so their own commands stay in the sandbox. A program's own
  window and scripts that need the graphics card itself are still for Claude engineers.
- Every engineer can run a ComfyUI workflow of their own and get back the pictures, videos and sound it makes. Only with
  the nodes that come with ComfyUI: add-ons and paid cloud nodes are refused.
- Staff take a question back as soon as the work can go on without your answer. They no longer keep one open just in case.
- When Claude is back, whoever asked you about work GPT couldn't reach hears why it failed, and takes the question back.

## 0.2.24 - 2026-12-28

- Choose GPT for cloud roles in Settings, or keep Claude and let GPT cover when needed.
  Claude reviews work done during temporary cover when it returns.
- GPT can handle six requests and six engineering runs at once by default, up from three each.
- Engineers who hit access restrictions during temporary GPT cover keep their notes for Claude.
- The dashboard tells you when Workforce restarts after an unexpected shutdown.

## 0.2.23 - 2026-12-28

- Activity, at the top of every page: all your businesses on one screen. What each one is doing or waiting for, what it finished
  today, and for every person what they're working on, their last steps and what's next.
- When Claude is back after its limit, leaders hear which jobs failed only because GPT was covering, and give them out again.
- When every job in a business waits for another one, its leader is told to decide after ten minutes, not two hours.

## 0.2.22 - 2026-12-28

- Before a website, app or shop goes public, a second person checks it: privacy, terms and refund pages, consent, only the
  data that's needed, the full price up front, and that everyone can use it. Legal pages are marked as drafts for a lawyer to read.
- Staff who design screens follow the same short guide: big targets, few choices, quick answers, motion that explains.
- No invented reviews, unproven claims, hidden fees or tricks, in any business.

## 0.2.21 - 2026-12-28

- Your businesses share a list of the free programs and skills staff tried: what each is for, its licence, and whether it
  worked. Staff see the ones that fit their task, so nobody looks for the same thing twice. Nothing is installed from it.
- What one business learns about a kind of job, such as what works for short videos, reaches the others that do that job.
- They also share facts about this computer, such as a drive you chose for files or a job that crashes it, so you're asked
  once. You can stop sharing any of them in the Playbook tab.
- Staff keep everything they make inside their business's own folder, big files and tests too.

## 0.2.20 - 2026-12-28

- Your everyday choices, what waits for your yes, and extra research sources follow your businesses to your other system.
  Changed differently on both, nothing is overwritten: Workforce tells you, and you choose again in Settings.
- Linux: the notes about a job that doesn't fit on the graphics card, and about ComfyUI stopping, work there too.
- An update can leave Ollama and ComfyUI open, so a picture that's being made isn't lost.

## 0.2.19 - 2026-12-28

- Programs that staff start give way to yours, so the computer stays quick while they work.
- When memory runs low, engineers wait and start one at a time, across all businesses. Their card says so.
- An engineer whose job doesn't fit on the graphics card is told to make it smaller.
- If ComfyUI crashes and leaves a job doing nothing, the graphics card goes to the next in line after about two minutes.
- ComfyUI is opened again by itself when it closed and staff need it, and never twice.
- Fixed: the button that starts ComfyUI said it was gone when it was installed in an unusual place.

## 0.2.18 - 2026-12-28

- Workforce no longer stops for a second or more each time it asks Ollama or ComfyUI something.
- The graphics card goes to the next in line at once when the program that had it crashes.
- After you answer a question, the list goes back to the top.
- Programs that staff leave running end when Workforce closes. Moving your businesses says what to close if something is in the way.
- First steps for one computer with Windows and Linux: staff are told which system they work on, and Workforce warns you if it wasn't closed properly in the other one.
- If the drive with your businesses can only be read, or was last used by a newer Workforce, it says so and changes nothing.
- Leaders are tried again after a usage limit resets, also when a smaller stand-in model couldn't do the step.
- GPT engineers are told their time limit, and a run that's cut off hands on where it was.
- GPT staff who wrongly say they have no tools are asked again in more cases, and less often without reason.

## 0.2.17 - 2026-12-28

- Settings has its own page, made simpler: your everyday choices on top, connections and advanced settings folded away.
- Choose where your businesses are saved. Staff keep working during the copy, and the old one stays until you delete it.
- Choose how often staff bring you choices, which plans need your yes, and whether staff use the web, without editing a file.
- New: start Workforce with the computer, quiet hours for phone notifications, and how often and how many backups to keep.
- Staff who wait for the graphics card say who has it and how many are first.
- Checking on a long background command is no longer mistaken for going in circles.
- Fixed in this version: in 0.2.16, tasks stopped by a usage limit weren't started again once it reset. They are now.
- If the drive with your businesses isn't connected, Workforce says so instead of opening empty.

## 0.2.16 - 2026-12-28

- Claude engineers may search and read the web in businesses where web access is on.
- A command that prints a huge amount no longer holds everyone up for seconds.
- GPT staff hear what was wrong with a garbled edit, instead of deciding that their tools are missing.
- GPT staff who say no results came back, when they did, are asked again instead of failing the task.
- After a crash, a step taken in the same instant as the last save is mentioned too.

## 0.2.15 - 2026-12-28

- You no longer get the same choice on two cards when a leader sends a newer one.
- On Windows, a command of several lines is refused with what to do instead. Before, only its first line ran and staff were told it worked.
- A task that a department leader forgot to hand on wakes that leader, instead of staying open for good.
- Bringing a fact in the roadmap up to date needn't come to you: leaders are shown how to put it under Progress. Real changes still do.

## 0.2.14 - 2026-12-28

- Pictures wait their turn in ComfyUI's line: the wait no longer counts against them, and one that's given up is taken out.
- Staff can give the picture tool a reference picture to work from.
- Staff can have the graphics card to themselves for a while, such as for making music: 15 minutes, an hour at most.
- Reports starts clean: only new ones are unread, and unfinished work isn't listed.
- Nobody asks you to open ComfyUI after a restart: Workforce opens it itself.
- Leaders know who on staff can look at pictures.
- A failed GPT worker's task no longer moves to one that can't reach ComfyUI or the internet.
- On a phone, Advanced shows more of the page: the meters are behind a Status button.
- After a crash or a power cut, staff who work inside Workforce carry on from their last minute instead of starting over.
- Staff look at what their last step did before they report that it failed.

## 0.2.13 - 2026-12-28

- Reports has its own tab: finished requests and research from every business, with unread ones marked.
- Ultra can run on Automatic: it rests when your Claude plan would run out before its reset, and comes back when there's room.
- Pop-up messages inside Workforce are fewer and shorter.
- Staff who wait for a picture, a download or a long build aren't called stuck.
- When you dismiss an approval card, the team can close the work without treating it as approved.
- Staff can open another task's full brief and result by its id.

## 0.2.12 - 2026-12-28

- When something you asked for is finished, you get a notification with the answer, if notifications are on. A tap opens the report.
- Lessons no longer count as unread in the bell, so reports and questions stand out.
- Roadmap cards show whole sentences.
- Staff check their work without opening windows, playing sound or showing pop-ups on your screen.
- Staff cards say when someone is waiting for a turn on Claude.
- An engineer's finished work is no longer lost when its program closes early.
- Staff search better for free tools and skill packs, and wait when GitHub asks them to instead of giving up.
- An engineer isn't called stuck while a long build or render runs.
- A note about low memory comes once, and only when it lasts.

## 0.2.11 - 2026-12-28

- Ultra mode now moves staff to stronger models too. A model you picked for someone stays.
- When staff research a choice, you get what they found and why. If they need your yes, it comes as a question.
- Staff look for a good free tool, with a licence that allows business use, before they build something big themselves.
- Staff read more websites, and don't try to get round a site that refuses.
- New in Setup, off until you switch it on: Agent Reach, for reading YouTube and news feeds.

## 0.2.10 - 2026-12-28

- A paused business keeps its questions to itself and shows them again when you resume it.
- Business facts and goals are no longer cut off. One that's too long asks you to shorten it, and your own answers are always kept whole.
- After a restart, engineers give ComfyUI and Ollama time to open before they call them closed.
- Leaders know which jobs a GPT engineer can't do, such as downloads and installs.

## 0.2.9 - 2026-12-28

- When work waits for you to do something, such as try the app, your staff put it on a card so you can see it.
- Plans arrive whole. Long steps, risks and costs are no longer cut off mid-sentence.
- Staff stop checking the same work again and again when nobody can run it yet.

## 0.2.8 - 2026-12-25

- On an Intel Mac, Setup no longer suggests free models that are too big for it.

## 0.2.7 - 2026-12-25

- On a Mac, Ollama starts with your Workforce settings, so models aren't loaded twice.
- On a Mac, Workforce notices when memory runs low and slows down.
- On a Mac, starting Workforce twice brings its window forward.

## 0.2.6 - 2026-12-25

- Emails your business sends no longer carry this computer's name in their hidden part.
- On a Mac, sending an email no longer takes half a minute.

## 0.2.5 - 2026-12-25

- New here? A welcome page helps you connect one AI, name your business and say what you want.
- On Windows, double-click Start Workforce. If Python is missing, it offers to install it.
- A ChatGPT plan alone is enough: when Claude isn't connected, your staff run on GPT.
- When someone starts a task in a business with many files, everyone else keeps working.

## 0.2.4 - 2026-12-25

- On a Mac, double-click Start Workforce to install it and to open it. This is new: nobody has tried it on a real Mac yet.
- On a Mac, quitting with Cmd+Q saves everything first, and Ollama and other programs are found.

## 0.2.3 - 2026-12-25

- Engineers who run on Claude Code carry on after a restart too, instead of starting their task over.
- A briefing no longer waits a minute for a busy graphics card.
- A paused task starts again even when what it waited for finished in the same instant.

## 0.2.2 - 2026-12-25

- A restart gives staff 5 minutes to reach a stopping point, not 10.
- A roadmap stays with the task that wrote it, even when another task starts in the same instant.
- Search results come in the same order on every computer.

## 0.2.1 - 2026-12-25

- When someone searches a big folder, everyone else keeps working. Before, Workforce could stand still for a minute.
- If Workforce ever stands still, the error log says where.
- Stopping someone who waits for the graphics card now always works on Python 3.11.
- On Linux, links to files in tables are saved the right way round.

## 0.2.0 - 2026-12-25

- A Simple view shows four tabs, shorter cards and only what needs you. Advanced view still has everything.
- Staff bring you real choices, some with pictures. Answer with one tap or in your own words, and see what your answer did.
- Messages let you talk with anyone on staff, and their replies are kept there.
- Ask the Chief of Staff in chat to put staff on a different model.
- Turn on automatic daily backups in Setup by choosing a folder for them.
- In Advanced view, Files keeps earlier versions of your work, so you can look back and put one back.
- The Ultra button spends more tokens for faster, more careful work. It stays off until you turn it on.
- Staff can run on GPT through your ChatGPT account, and GPT can cover when Claude reaches its limit.
- You can pause a whole business and start it again later.
- Staff run long commands in the background, without opening terminal windows on your screen.
- Restart from the menu waits for a good moment. Most staff then carry on exactly where they stopped.
- The shortcut opens Workforce by itself, with no black window to keep open. Opening it twice brings up the window you have.
- Copy problem report in the menu gives you a short text for a bug report, with names, folders and keys left out.
- Work that has to wait is set aside, not marked as failed. Work waiting on a colleague's files carries on by itself.
- The same work uses fewer tokens, and today's token counts are still there after a restart.
- Workforce no longer freezes for a moment every few seconds when your businesses have a lot saved.
- A busy computer is no longer shown as offline after one slow answer. On Windows, your phone no longer gets locked out until a restart.
- Other websites open in your browser can't change anything in Workforce. Claude Code staff no longer get your email password or other services' keys.

## 0.1.0

- The first version: a company of AI staff that you run from a dashboard.
