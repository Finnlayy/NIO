import { Metadata } from "next";
import { FaultMatrix } from "../../faults/FaultMatrix";

export const metadata: Metadata = {
  title: "Fehlermatrix · NIO",
};

export default function FaultsPage() {
  return <FaultMatrix />;
}
