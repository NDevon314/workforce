/* Display summaries only. Stored text and submitted answers stay exactly as written. */
const PlainWords = (() => {
  const reference = /\b(ag|tk|dr|q)_[a-z0-9]+\b/gi;
  const types = { ag: "a staff member", tk: "a task", dr: "a request", q: "a question" };
  const actions = {
    read: "Reading a file", read_file: "Reading a file", write: "Writing a file", write_file: "Writing a file",
    edit: "Editing a file", edit_file: "Editing a file", grep: "Searching files", glob: "Finding files",
    search_files: "Searching files", list_files: "Checking the folder", list_directory: "Checking the folder",
    bash: "Running a command", powershell: "Running a command", run_command: "Running a command",
    websearch: "Searching the web", web_search: "Searching the web", web_fetch: "Reading a web page",
    send_message: "Sending a message", ask_boss: "Asking for a decision", report_to_boss: "Sending an update",
    assign_task: "Assigning work", complete_task: "Reporting a result", team_status: "Checking team progress",
    fetch_url: "Reading a web page", run_workflow: "Running a saved workflow",
    ask_local_model: "Consulting the local AI", finish: "Finishing this step",
    report_progress: "Updating progress", end_turn: "Finishing this step", hire: "Hiring a team member",
    set_tier: "Changing a model", generate_image: "Making an image", submit_plan: "Sharing a plan"
  };
  function describe(value, state = {}, kind = "") {
    const text = String(value ?? "");
    const call = /^\s*([\w.]+)\s*(?:\(|\{|$)/.exec(text);
    const verb = call?.[1].toLowerCase().split(/__|\./).pop();
    if (kind === "tool" || (verb && Object.hasOwn(actions, verb) && /[({]/.test(text))) {
      const action = Object.hasOwn(actions, verb) ? actions[verb] : "Using a tool";
      const path = /"(?:file_path|path)"\s*:\s*"([^"]+)"/.exec(text)?.[1];
      return path ? action + " - " + path.split(/[\\/]/).pop() : action;
    }
    if (/^\s*(?:\{\s*"|\[\s*\{|Traceback \(|def \w+\(|import \w+\s*\n|<!)|\n\s*\d+\t/.test(text))
      return kind === "error" ? "Something went wrong. See the error details." : "Technical output is available below.";
    return text.replace(/ \((?:tk|dr|q)_[a-z0-9]+\)/gi, "").replace(/\b(question) q_[a-z0-9]+/gi, "$1")
      .replace(/(^|from |for |to |by )([^\n:()]{2,60}) \(\2\)/g, "$1$2").replace(reference, (id, type) => {
      const title = state.agents?.[id]?.name || state.tasks?.[id]?.title || state.directives?.[id]?.text;
      return title ? String(title).split("\n")[0].slice(0, 70).replace(/\b(?:ag|tk|dr|q)_[a-z0-9]+\b/gi, "").trim() || types[type.toLowerCase()] : types[type.toLowerCase()];
    }).replace(/\b(?:tier[: ]+)([\w-]+)/gi, (all, key) => state.config?.tiers?.[key]?.model || all)
      .replace(/\b(?:read_file|write_file|list_files|run_command|assign_task|send_message|ask_boss|report_to_boss|team_status|set_tier)\b/g,
        key => actions[key].toLowerCase());
  }
  function staffStep(text) {
    const action = describe(text, {}, "tool").split(" - ")[0];
    if (!action.endsWith(" a file")) return action;
    const ext = /"(?:file_path|path)"\s*:\s*"[^"]+\.([a-z0-9]+)"/i.exec(text)?.[1].toLowerCase();
    const type = /^(png|jpg|jpeg|webp|svg)$/.test(ext) ? "an image" :
      /^(js|py|ps1|sh|ts)$/.test(ext) ? "a script" :
      /^(csv|xlsx)$/.test(ext) ? "a spreadsheet" :
      /^(pdf|txt|docx|md)$/.test(ext) ? "a document" : "a file";
    return action.replace(/a file$/, type);
  }
  return { describe, staffStep };
})();
if (typeof module !== "undefined") module.exports = PlainWords;
