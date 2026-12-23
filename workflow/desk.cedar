// The repair desk's tool policy, deny by default: only the persona that runs the fleet uses it.
@id("use-repair-desk")
permit (
  principal == Persona::"fleet-manager",
  action in
    [Action::"run_own_query",
     Action::"read_list",
     Action::"ask_person",
     Action::"withdraw_plan",
     Action::"finish_task"],
  resource == Desk::"repair"
);
