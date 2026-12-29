    found = []
    for index, rank in enumerate(RANKS):
        role = member.guild.get_role(rank["id"])
        if role and role in member.roles:
            found.append(index)
    return min(found) if found else None


def eligibility(member):
    """
    Client alone / Client + Notifications only are blocked.
    Client + Vouched or any higher rank are allowed.
    Non-clients with any Galaxy rank are allowed.
    """
    current = get_member_rank(member)
    if current is None:
        return False, None, "You need at least one Galaxy rank."
    if has_client_role(member) and current == len(RANKS) - 1:
        return False, None, "Client + Notifications only cannot gamble. You need Vouched or higher."
    return True, current, None


async def change_rank(member, new_index):
    guild = member.guild
    target = guild.get_role(RANKS[new_index]["id"])
    if target is None:
        raise RuntimeError(f"Discord role is missing: {RANKS[new_index]['name']}")

    rank_roles = [
        role for rank in RANKS
        if (role := guild.get_role(rank["id"])) is not None
    ]
    held_rank_roles = [role for role in rank_roles if role in member.roles]

    # Remove only Galaxy rank roles. The Client role and all unrelated roles stay.
    if held_rank_roles:
        await member.remove_roles(*held_rank_roles, reason="Galaxy Gamble rank update")
    await member.add_roles(target, reason="Galaxy Gamble rank update")


@bot.tree.command(name="gamble", description="Open the Galaxy Gamble website")
async def gamble(interaction: discord.Interaction):
