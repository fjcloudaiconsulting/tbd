// Keep the AI Terms and Privacy Policy in sync with the tools marked "write".
export default function ChangePermissions() {
  return (
    <>
      <p>
        A connected AI app with read-only access cannot change your data.
        With change access, each change starts as a proposal. You can confirm
        it in your browser. The app can also confirm its own proposal with
        the same token, but only for the edits listed below.
      </p>
      <ul>
        <li>Change an existing budget amount or move allocations between budgets in the same billing period.</li>
        <li>
          Rename an account or account type, activate or deactivate an account,
          change the default account, or edit the payment source or opening balance date.
        </li>
        <li>
          Edit a category&rsquo;s name, type or description. Changing a main
          category&rsquo;s type also changes the type of its subcategories.
        </li>
        <li>
          Change one transaction&rsquo;s category, description or date, or
          correct its settlement date after it has settled. Changing the
          category can also set a rule for future transactions with similar
          descriptions in your organization. Automatic access never sets this rule.
        </li>
        <li>
          Pause a recurring transaction or change its description or category.
          Description and category edits also apply to pending
          transactions in the series that still have the old value.
        </li>
      </ul>
      <p>
        <strong>For all other changes, only you can confirm the proposal.</strong>{" "}
        Open The Better Decision in your browser to do so.
        You must do this to create or delete a transaction, change a transaction
        amount, adjust an account balance or import a statement.
        A connected app can never confirm these changes, even with automatic access.
      </p>
      <p>
        An app with automatic access can make the listed edits without
        asking you first. It cannot make an account the default if another
        account is already the default.
        Apps connected through sign-in never get automatic access.
      </p>
      <p>
        A proposal expires after at most 10 minutes. It can expire sooner,
        for example when a shared statement preview expires.
      </p>
    </>
  );
}
