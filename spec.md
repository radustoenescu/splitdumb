Splitdumb
=========

- two authenticated users only
- multiple currencies
    - summary/total expenses should be able to coerce (through a free public API) all expenses to one, configurable, base currency
- since there are only 2 users - computing balances (who owns what) should be done through SQL queries only, no need for fancy balance computation algorithms that minimize transactions etc
- each expense is defined by
  - who made it (may not be the logged in user - in case the expense is added on the behalf of the other user)
  - what is the split proportion
    - is owned full amount
    - owns full amount
    - 50/50
    - custom amount (percentages)
  - amount (float)
  - tags (see later), 0 or many
- tags
  - can be any alphanumeric, including '-', '_', '@', but no spaces
  - can be added ad-hoc when an expense is entered
- user
  - defined by a balance (positive, or negative - if owns money)
  - button to settle (adds an expense named settle-datetime - where date is the date and time of the settlement, settle expenses are tagged automatically with "settlement")

- screens (app functions)
  - expenses - list of expenes (show last week, with "infinite scroll" bringing a month at a time), with button to add expense (takes you to add expense screen) and settle (with confirmation)
    - taping an expense takes you to edit expense
  - edit expense - change its attributes, or delete it
    - settle-typed expenses should also be editable, but cannot change things that make no sense - can add tags but cannot remove "settlement" tag
  - add expense
  - analytics
    - at the moment a screen showing the expenses filtered by tag (one more, with and/or) and date range