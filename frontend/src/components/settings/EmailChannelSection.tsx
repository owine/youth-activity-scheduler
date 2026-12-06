import { useState } from 'react';
import { touchedFormErrors } from '@/lib/formError';
import { useForm } from '@tanstack/react-form';
import { z } from 'zod';
import { Button } from '@/components/ui/button';
import { ErrorBanner } from '@/components/common/ErrorBanner';
import { ConfirmDialog } from '@/components/common/ConfirmDialog';
import { CredentialField } from './CredentialField';
import { TestSendButton } from './TestSendButton';
import { useUpdateHousehold } from '@/lib/mutations';
import { useHousehold } from '@/lib/queries';
import { apiErrorDetail } from '@/lib/api';
import type { SmtpConfig, ForwardEmailConfig } from '@/lib/types';

// Schemas: credentials are optional values now. Empty → fall back to env.
const smtpSchema = z.object({
  transport: z.literal('smtp'),
  host: z.string().min(1, 'Host is required'),
  port: z.number().int().min(1).max(65535),
  username: z.string(),
  password_value: z.string(),
  use_tls: z.boolean(),
  from_addr: z.string().email('Valid email required'),
  from_name: z.string(),
  to_addrs: z.string().min(1, 'At least one recipient required'),
  api_token_value: z.string(),
});

const forwardEmailSchema = z.object({
  transport: z.literal('forwardemail'),
  host: z.string(),
  port: z.number(),
  username: z.string(),
  password_value: z.string(),
  use_tls: z.boolean(),
  api_token_value: z.string(),
  from_addr: z.string().email('Valid email required'),
  from_name: z.string(),
  to_addrs: z.string().min(1, 'At least one recipient required'),
});

const schema = z.discriminatedUnion('transport', [smtpSchema, forwardEmailSchema]);

export function EmailChannelSection() {
  const update = useUpdateHousehold();
  const household = useHousehold();
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [showDisableConfirm, setShowDisableConfirm] = useState(false);

  const smtpStatus = household.data?.credential_status?.['smtp_password'];
  const fwdStatus = household.data?.credential_status?.['forwardemail_api_token'];

  // Pre-populate non-secret fields from the saved (redacted) config.
  // Secret *_value fields stay blank — the credential_status badge
  // tells the user where the secret resolves; they can paste a new
  // value to override or leave blank to keep the stored one.
  const saved = household.data?.smtp_config_json as Record<string, unknown> | null | undefined;
  const savedTransport = (saved?.transport as 'smtp' | 'forwardemail' | undefined) ?? 'smtp';
  const form = useForm({
    defaultValues: {
      transport: savedTransport,
      host: (saved?.host as string | undefined) ?? '',
      port: (saved?.port as number | undefined) ?? 587,
      username: (saved?.username as string | undefined) ?? '',
      password_value: '',
      use_tls: (saved?.use_tls as boolean | undefined) ?? true,
      from_addr: (saved?.from_addr as string | undefined) ?? '',
      from_name: (saved?.from_name as string | undefined) ?? '',
      to_addrs: Array.isArray(saved?.to_addrs) ? (saved!.to_addrs as string[]).join(', ') : '',
      api_token_value: '',
    },
    validators: { onChange: schema, onMount: schema },
    onSubmit: async ({ value }) => {
      setErrorMsg(null);
      try {
        const to_addrs = value.to_addrs
          .split(',')
          .map((s) => s.trim())
          .filter(Boolean);

        let config: SmtpConfig | ForwardEmailConfig;

        if (value.transport === 'smtp') {
          config = {
            transport: 'smtp',
            host: value.host,
            port: value.port,
            use_tls: value.use_tls,
            from_addr: value.from_addr,
            ...(value.from_name.trim() ? { from_name: value.from_name.trim() } : {}),
            to_addrs,
            ...(value.username?.trim() ? { username: value.username.trim() } : {}),
            ...(value.password_value?.trim()
              ? { password_value: value.password_value.trim() }
              : {}),
          };
        } else {
          config = {
            transport: 'forwardemail',
            from_addr: value.from_addr,
            ...(value.from_name.trim() ? { from_name: value.from_name.trim() } : {}),
            to_addrs,
            ...(value.api_token_value?.trim()
              ? { api_token_value: value.api_token_value.trim() }
              : {}),
          };
        }

        await update.mutateAsync({ smtp_config_json: config });
        // Wipe the secret inputs after save so they don't sit in the DOM.
        form.setFieldValue('password_value', '');
        form.setFieldValue('api_token_value', '');
      } catch (err) {
        const detail = apiErrorDetail(err);
        setErrorMsg(detail ?? (err as Error).message);
      }
    },
  });

  return (
    <section className="space-y-3">
      <h2 className="text-xs font-semibold uppercase text-muted-foreground">Email Channel</h2>
      {errorMsg && <ErrorBanner message={errorMsg} />}
      <form
        onSubmit={(e) => {
          e.preventDefault();
          form.handleSubmit();
        }}
        className="space-y-3 max-w-xl"
      >
        {/* Transport selector */}
        <form.Field
          name="transport"
          children={(field) => (
            <div>
              <label htmlFor="transport" className="block text-sm font-medium">
                Transport
              </label>
              <select
                id="transport"
                value={field.state.value}
                onChange={(e) => field.handleChange(e.target.value as 'smtp' | 'forwardemail')}
                onBlur={field.handleBlur}
                className="mt-1 block w-full rounded border border-input px-3 py-2"
              >
                <option value="smtp">SMTP</option>
                <option value="forwardemail">ForwardEmail</option>
              </select>
            </div>
          )}
        />

        {/* Conditional rendering based on transport */}
        <form.Subscribe selector={(s) => s.values.transport}>
          {(transport) => (
            <>
              {transport === 'smtp' ? (
                <>
                  <form.Field
                    name="host"
                    children={(field) => (
                      <div>
                        <label htmlFor="host" className="block text-sm font-medium">
                          SMTP Host
                        </label>
                        <input
                          id="host"
                          type="text"
                          value={field.state.value}
                          onChange={(e) => field.handleChange(e.target.value)}
                          onBlur={field.handleBlur}
                          aria-invalid={field.state.meta.errors.length > 0}
                          className="mt-1 block w-full rounded border border-input px-3 py-2"
                          placeholder="smtp.example.com"
                        />
                        {touchedFormErrors(field.state.meta).map((m, i) => (
                          <p key={i} className="mt-1 text-xs text-destructive">
                            {m}
                          </p>
                        ))}
                      </div>
                    )}
                  />

                  <form.Field
                    name="port"
                    children={(field) => (
                      <div>
                        <label htmlFor="port" className="block text-sm font-medium">
                          SMTP Port
                        </label>
                        <input
                          id="port"
                          type="number"
                          value={field.state.value}
                          onChange={(e) => field.handleChange(Number(e.target.value))}
                          onBlur={field.handleBlur}
                          aria-invalid={field.state.meta.errors.length > 0}
                          className="mt-1 block w-full rounded border border-input px-3 py-2"
                          min="1"
                          max="65535"
                        />
                        {touchedFormErrors(field.state.meta).map((m, i) => (
                          <p key={i} className="mt-1 text-xs text-destructive">
                            {m}
                          </p>
                        ))}
                      </div>
                    )}
                  />

                  <form.Field
                    name="username"
                    children={(field) => (
                      <div>
                        <label htmlFor="username" className="block text-sm font-medium">
                          Username (optional)
                        </label>
                        <input
                          id="username"
                          type="text"
                          value={field.state.value}
                          onChange={(e) => field.handleChange(e.target.value)}
                          onBlur={field.handleBlur}
                          className="mt-1 block w-full rounded border border-input px-3 py-2"
                          placeholder="Optional; omitted if blank"
                        />
                      </div>
                    )}
                  />

                  <form.Field
                    name="password_value"
                    children={(field) => (
                      <CredentialField
                        id="password_value"
                        label="Password (optional)"
                        hint="Optional. Some SMTP servers use IP-based auth."
                        value={field.state.value}
                        onChange={field.handleChange}
                        onBlur={field.handleBlur}
                        status={smtpStatus}
                        errors={touchedFormErrors(field.state.meta)}
                      />
                    )}
                  />

                  <form.Field
                    name="use_tls"
                    children={(field) => (
                      <label className="flex items-center gap-2">
                        <input
                          type="checkbox"
                          checked={field.state.value}
                          onChange={(e) => field.handleChange(e.target.checked)}
                          className="rounded"
                        />
                        <span className="text-sm font-medium">Use TLS</span>
                      </label>
                    )}
                  />
                </>
              ) : (
                <form.Field
                  name="api_token_value"
                  children={(field) => (
                    <CredentialField
                      id="api_token_value"
                      label="ForwardEmail API Token"
                      value={field.state.value}
                      onChange={field.handleChange}
                      onBlur={field.handleBlur}
                      status={fwdStatus}
                      errors={touchedFormErrors(field.state.meta)}
                    />
                  )}
                />
              )}
            </>
          )}
        </form.Subscribe>

        {/* Shared from_name, from_addr and to_addrs fields */}
        <form.Field
          name="from_name"
          children={(field) => (
            <div>
              <label htmlFor="from_name" className="block text-sm font-medium">
                From Name (optional)
              </label>
              <input
                id="from_name"
                type="text"
                value={field.state.value}
                onChange={(e) => field.handleChange(e.target.value)}
                onBlur={field.handleBlur}
                className="mt-1 block w-full rounded border border-input px-3 py-2"
                placeholder="Youth Activity Scheduler"
              />
            </div>
          )}
        />

        <form.Field
          name="from_addr"
          children={(field) => (
            <div>
              <label htmlFor="from_addr" className="block text-sm font-medium">
                From Address
              </label>
              <input
                id="from_addr"
                type="email"
                value={field.state.value}
                onChange={(e) => field.handleChange(e.target.value)}
                onBlur={field.handleBlur}
                aria-invalid={field.state.meta.errors.length > 0}
                className="mt-1 block w-full rounded border border-input px-3 py-2"
                placeholder="noreply@example.com"
              />
              {touchedFormErrors(field.state.meta).map((m, i) => (
                <p key={i} className="mt-1 text-xs text-destructive">
                  {m}
                </p>
              ))}
            </div>
          )}
        />

        <form.Field
          name="to_addrs"
          children={(field) => (
            <div>
              <label htmlFor="to_addrs" className="block text-sm font-medium">
                To Addresses (comma-separated)
              </label>
              <input
                id="to_addrs"
                type="text"
                value={field.state.value}
                onChange={(e) => field.handleChange(e.target.value)}
                onBlur={field.handleBlur}
                aria-invalid={field.state.meta.errors.length > 0}
                className="mt-1 block w-full rounded border border-input px-3 py-2"
                placeholder="admin@example.com, support@example.com"
              />
              {touchedFormErrors(field.state.meta).map((m, i) => (
                <p key={i} className="mt-1 text-xs text-destructive">
                  {m}
                </p>
              ))}
            </div>
          )}
        />

        {/* Action buttons */}
        <div className="flex items-center gap-3 pt-2">
          <form.Subscribe selector={(state) => state.canSubmit}>
            {(canSubmit) => (
              <Button type="submit" disabled={update.isPending || !canSubmit}>
                {update.isPending ? 'Saving…' : 'Save'}
              </Button>
            )}
          </form.Subscribe>

          <TestSendButton channel="email" label="Send test email" dirty={form.state.isDirty} />

          <Button
            type="button"
            variant="outline"
            onClick={() => setShowDisableConfirm(true)}
            disabled={update.isPending}
          >
            Disable channel
          </Button>
        </div>
      </form>

      <ConfirmDialog
        open={showDisableConfirm}
        onOpenChange={setShowDisableConfirm}
        title="Disable email channel?"
        description="Existing alert routing entries pointing to email will be cleared."
        confirmLabel="Disable"
        destructive
        onConfirm={async () => {
          setShowDisableConfirm(false);
          try {
            setErrorMsg(null);
            await update.mutateAsync({ smtp_config_json: null });
          } catch (err) {
            const detail = apiErrorDetail(err);
            setErrorMsg(detail ?? (err as Error).message);
          }
        }}
      />
    </section>
  );
}
