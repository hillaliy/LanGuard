import { useEffect, useState } from 'react';
import { Alert, Anchor, Badge, Button, Group, NumberInput, PasswordInput, SimpleGrid, Stack, Switch, Text, TextInput } from '@mantine/core';
import { IconBroadcast, IconPlugConnected, IconRefresh } from '@tabler/icons-react';
import { apiRequest } from '../api';
import { formatDate } from '../utils/date';
import { showErrorNotification, showServerNotification } from '../utils/notifications';

const ENDPOINT = 'integrations/mqtt/';
const DEFAULTS = { enabled: false, host: '', port: 1883, tls: false, verify_ssl: true, username: '', password: '',
  topic_prefix: 'languard', discovery: true, discovery_prefix: 'homeassistant', include_addresses: false };
const CONNECTION = ['host', 'port', 'tls', 'verify_ssl', 'username', 'password'];

export default function MqttIntegrationSettings({ timeZone }) {
  const [form, setForm] = useState(DEFAULTS);
  const [saved, setSaved] = useState(null);
  const [busy, setBusy] = useState('load');
  const [error, setError] = useState('');

  function hydrate(data) {
    setSaved(data);
    setForm({ ...DEFAULTS, ...Object.fromEntries(Object.keys(DEFAULTS)
      .filter(key => key !== 'password').map(key => [key, data[key]])) });
  }

  async function run(action, work) {
    setBusy(action);
    setError('');
    try {
      await work();
    } catch (err) {
      setError(err.message);
      showErrorNotification(err);
    } finally {
      setBusy('');
    }
  }

  const load = () => run('load', async () => hydrate((await apiRequest(ENDPOINT, { timeoutMs: 8000 })).data));
  useEffect(() => { load(); }, []);

  const set = (key, value) => setForm(current => ({ ...current, [key]: value }));
  const locked = !saved || !!busy;
  const dirty = !!saved && Object.keys(DEFAULTS).some(key => key === 'password' ? !!form.password : form[key] !== saved[key]);
  const payload = { ...form, host: form.host.trim(), topic_prefix: form.topic_prefix.trim(),
    discovery_prefix: form.discovery_prefix.trim() };
  const text = (key, label, props = {}) => <TextInput label={label} autoComplete="off" value={form[key]} disabled={locked}
    onChange={event => set(key, event.currentTarget.value)} {...props} />;
  const toggle = (key, label, props = {}) => <Switch label={label} checked={form[key]} disabled={locked}
    onChange={event => set(key, event.currentTarget.checked)} {...props} />;

  return (
    <Stack className="settings-subsection" gap="sm">
      <Group justify="space-between">
        <Group gap="sm">
          <IconBroadcast size={24} aria-hidden="true" />
          <Text fw={700}>MQTT and Home Assistant</Text>
          {toggle('enabled', 'Enabled')}
        </Group>
        <Badge color={saved?.configured && saved.enabled ? 'teal' : 'gray'}>
          {saved?.configured ? 'Configured' : 'Not configured'}
        </Badge>
      </Group>
      <Text size="sm" c="dimmed">
        Publishes the presence of Known devices. Anyone who can read the broker can see their names.
      </Text>
      <SimpleGrid cols={{ base: 1, md: 2 }}>
        {text('host', 'Broker host', { placeholder: '192.168.1.10' })}
        <NumberInput label="Broker port" min={1} max={65535} allowDecimal={false} value={form.port}
          disabled={locked} onChange={value => set('port', Number(value) || 1883)} />
        {text('username', 'Username')}
        <PasswordInput label="Password" autoComplete="new-password" value={form.password} disabled={locked}
          placeholder={saved?.has_password ? 'Saved password' : ''}
          onChange={event => set('password', event.currentTarget.value)} />
        {text('topic_prefix', 'Topic prefix')}
        {text('discovery_prefix', 'Discovery prefix', { disabled: locked || !form.discovery })}
      </SimpleGrid>
      <Group gap="lg">
        {toggle('tls', 'Use TLS')}
        {toggle('verify_ssl', 'Verify TLS certificate', { disabled: locked || !form.tls })}
        {toggle('discovery', 'Home Assistant discovery')}
        {toggle('include_addresses', 'Include IP and MAC addresses')}
      </Group>
      {(error || saved?.last_error) && <Alert color="red" title="MQTT">{error || saved.last_error}</Alert>}
      <Text size="sm" c="dimmed">
        {saved?.last_publish_at ? `Last publish: ${formatDate(saved.last_publish_at, timeZone)}` : 'Nothing published yet'}
      </Text>
      <Group gap="sm">
        <Anchor href="https://hillaliy.github.io/LanGuard/docs/integrations#mqtt-and-home-assistant"
          target="_blank" rel="noopener noreferrer" size="sm">MQTT setup</Anchor>
        <Button variant="default" leftSection={<IconPlugConnected size={18} />} loading={busy === 'test'}
          disabled={!payload.host || locked}
          onClick={() => run('test', async () => showServerNotification(await apiRequest(`${ENDPOINT}test/`, {
            method: 'POST', body: Object.fromEntries(CONNECTION.map(key => [key, payload[key]])), timeoutMs: 15000,
          })))}>Test connection</Button>
        <Button loading={busy === 'save'} disabled={!dirty || locked || (form.enabled && !payload.host)}
          onClick={() => run('save', async () => {
            const response = await apiRequest(ENDPOINT, { method: 'PUT', body: payload, timeoutMs: 8000 });
            hydrate(response.data);
            showServerNotification(response);
          })}>Save MQTT settings</Button>
        <Button variant="light" leftSection={<IconRefresh size={18} />} loading={busy === 'republish'}
          disabled={!saved?.enabled || dirty || locked}
          onClick={() => run('republish', async () => showServerNotification(
            await apiRequest(`${ENDPOINT}republish/`, { method: 'POST', timeoutMs: 8000 })))}>Republish all</Button>
        {saved && !dirty && <Button variant="subtle" disabled={!!busy} onClick={load}>Refresh status</Button>}
        {!saved && !busy && <Button variant="default" onClick={load}>Retry</Button>}
      </Group>
    </Stack>
  );
}
