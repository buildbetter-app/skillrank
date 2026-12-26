import { RegistryClient } from "../components/RegistryClient";
import { registryRow, skills } from "../lib/catalog";

export default function Home() {
  return <RegistryClient skills={skills.map(registryRow)} />;
}
